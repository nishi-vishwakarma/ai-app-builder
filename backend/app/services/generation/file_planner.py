"""Stage 3: the file manifest, and the order in which files are generated.

Ordering is a topological sort (Kahn's algorithm) over ``depends_on``: a file is
generated only after the files it uses, so the model can be shown their real
contents. Ties are broken by the planner's ``generation_order`` then by path.
Cycles cannot be ordered strictly; they are broken by taking the remaining file
with the lowest ``generation_order`` (reported as a warning).
"""

from __future__ import annotations

import heapq
from pathlib import PurePosixPath

from app.schemas.generation import ArchitecturePlan, Dependencies, FileManifest, PlannedFile, RequirementAnalysis
from app.services.generation.architecture_generator import architecture_brief, requirements_brief
from app.services.generation.app_shape import SIMPLE_PAGE, SIMPLE_PAGE_FILES, WEB_APP_SHAPE, shape_rules
from app.services.llm.base_provider import ChatMessage, CompletionRequest
from app.services.llm.provider_manager import AIContext, ProviderManager

SYSTEM = """You are a tech lead planning the files of an application before it is written.
List EVERY file needed for the application to install, run and pass its tests, and nothing more.

Rules:
- Paths are relative, use forward slashes, and must not start with '/' or contain '..'.
- Include the dependency manifest (requirements.txt for Python, package.json for Node) and a short README.md.
- Do not include binary files (images, fonts), lock files, virtual environments, node_modules or build output.
- depends_on lists the OTHER planned files this file imports or references. generation_order: lower first.
- entry_point is the file that starts the application (main.py)."""
BASE = SYSTEM
SYSTEM += "\n\n" + WEB_APP_SHAPE


def system_prompt(shape: str | None = None) -> str:
    return BASE + "\n\n" + shape_rules(shape)


class PlanningError(Exception):
    pass


async def request_manifest(
    ai: ProviderManager,
    requirements: RequirementAnalysis,
    clarifications: list[dict] | None,
    architecture: ArchitecturePlan,
    ctx: AIContext,
    *,
    max_files: int,
    max_output_tokens: int,
    shape: str | None = None,
):
    request = CompletionRequest(
        messages=[
            ChatMessage(role="system", content=system_prompt(shape)),
            ChatMessage(
                role="user",
                content=requirements_brief(requirements, clarifications)
                + "\n\nArchitecture (JSON):\n"
                + architecture_brief(architecture)
                + f"\n\nPlan at most {max_files} files.",
            ),
        ],
        temperature=0.1,
        max_output_tokens=max_output_tokens,
    )
    return await ai.complete_json(request, FileManifest, ctx)


def finalize_manifest(
    manifest: FileManifest, architecture: ArchitecturePlan, *, max_files: int, shape: str | None = None
) -> tuple[list[PlannedFile], list[str]]:
    """Deduplicate, add missing dependency manifests, enforce limits, and order files.

    A simple page keeps only page files (HTML, CSS, JavaScript, README): a small model may still plan a server.
    Returns (ordered files, warnings). Raises ``PlanningError`` for plans that cannot be used.
    """
    warnings: list[str] = []
    if shape == SIMPLE_PAGE:
        manifest, architecture, warnings = _page_only(manifest, architecture)
    files: dict[str, PlannedFile] = {}
    for item in manifest.files:
        key = item.path.lower()  # Windows paths are case-insensitive
        if key in {p.lower() for p in files}:
            raise PlanningError(f"The file plan lists '{item.path}' twice")
        files[item.path] = item

    lowered = {p.lower() for p in files}
    if architecture.dependencies.python and not any(
        p.endswith("requirements.txt") or p.endswith("pyproject.toml") for p in lowered
    ):
        files["requirements.txt"] = PlannedFile(
            path="requirements.txt", file_type="text", purpose="Python dependencies (pip requirements)",
            generation_order=-1,
        )
        warnings.append("Added requirements.txt: the architecture declares Python dependencies")
    if (architecture.dependencies.node or architecture.dependencies.node_dev) and "package.json" not in {
        p.rsplit("/", 1)[-1] for p in lowered
    }:
        files["package.json"] = PlannedFile(
            path="package.json", file_type="json", purpose="Node.js package manifest with dependencies and scripts",
            generation_order=-1,
        )
        warnings.append("Added package.json: the architecture declares Node dependencies")

    if len(files) > max_files:
        raise PlanningError(f"The file plan has {len(files)} files; the limit is {max_files}")
    if manifest.entry_point not in files:
        warnings.append(f"Entry point '{manifest.entry_point}' is not in the file plan")

    for item in files.values():
        unknown = [d for d in item.depends_on if d not in files]
        if unknown:
            warnings.append(f"{item.path}: ignored unknown dependencies {unknown}")
        item.depends_on = [d for d in item.depends_on if d in files and d != item.path]
    link_pages(files)

    ordered, cycle_breaks = order_files(list(files.values()))
    if cycle_breaks:
        warnings.append("Circular file dependencies were broken at: " + ", ".join(cycle_breaks))
    return ordered, warnings


def _page_only(manifest: FileManifest, architecture: ArchitecturePlan) -> tuple[FileManifest, ArchitecturePlan, list[str]]:
    keep = [f for f in manifest.files if f.path.lower().endswith(SIMPLE_PAGE_FILES)
            and not PurePosixPath(f.path.lower()).name.startswith(("test", "server", "main."))
            and not any(part in ("tests", "test", "__tests__", "server", "backend") for part in PurePosixPath(f.path.lower()).parts)]
    dropped = [f.path for f in manifest.files if f not in keep]
    if not any(f.path.lower().endswith((".html", ".htm")) for f in keep):
        raise PlanningError("The file plan has no web page (index.html)")
    pages = [f.path for f in keep if f.path.lower().endswith((".html", ".htm"))]
    entry = manifest.entry_point if manifest.entry_point in pages else next(
        (p for p in pages if p.lower() == "index.html"), pages[0])
    warnings = [f"Left out {', '.join(dropped)}: a simple page needs no server, dependencies or tests"] if dropped else []
    return (manifest.model_copy(update={"files": keep, "entry_point": entry}),
            architecture.model_copy(update={"dependencies": Dependencies()}), warnings)


WEB_FOLDERS = ("static", "public", "www", "web", "frontend", "client", "assets", "js", "css")


def link_pages(files: dict[str, PlannedFile]) -> None:
    """A page's script and stylesheet are written after the page, and see it in full: they must use the ids and
    classes the page really has. The stylesheet also sees the script (classes the script adds)."""
    pages = [p for p in files if p.lower().endswith((".html", ".htm"))]

    def serves(page: str, path: str) -> bool:  # the page is in the file's folder or a folder above it
        page_dir, folder = PurePosixPath(page).parent, PurePosixPath(path).parent
        if page_dir == folder:
            return True
        if page_dir not in folder.parents:
            return False
        return page_dir != PurePosixPath(".") or folder.parts[0].lower() in WEB_FOLDERS

    scripts = [p for p in files if p.lower().endswith((".js", ".mjs")) and any(serves(pg, p) for pg in pages)]
    for path in files:
        lower = path.lower()
        if not lower.endswith((".js", ".mjs", ".css")):
            continue
        own_pages = [pg for pg in pages if serves(pg, path)]
        needs = own_pages + ([s for s in scripts if set(own_pages) & {pg for pg in pages if serves(pg, s)}]
                             if lower.endswith(".css") else [])
        item = files[path]
        item.depends_on = list(dict.fromkeys([*item.depends_on, *needs]))
        for page in own_pages:  # the page may list its script; written first, it only needs the file's name
            files[page].depends_on = [d for d in files[page].depends_on if d != path]


def order_files(files: list[PlannedFile]) -> tuple[list[PlannedFile], list[str]]:
    by_path = {f.path: f for f in files}
    remaining_deps = {f.path: set(f.depends_on) for f in files}
    dependents: dict[str, list[str]] = {f.path: [] for f in files}
    for f in files:
        for dep in f.depends_on:
            dependents[dep].append(f.path)

    def key(path: str) -> tuple[int, str]:
        return by_path[path].generation_order, path

    ready = [key(p) for p, deps in remaining_deps.items() if not deps]
    heapq.heapify(ready)
    ordered: list[PlannedFile] = []
    done: set[str] = set()
    cycle_breaks: list[str] = []
    while len(ordered) < len(files):
        if not ready:  # cycle: release the lowest-order remaining file
            path = min((p for p in by_path if p not in done), key=key)
            cycle_breaks.append(path)
            heapq.heappush(ready, key(path))
        _, path = heapq.heappop(ready)
        if path in done:
            continue
        done.add(path)
        ordered.append(by_path[path])
        for child in dependents[path]:
            remaining_deps[child].discard(path)
            if not remaining_deps[child] and child not in done:
                heapq.heappush(ready, key(child))
    return ordered, cycle_breaks
