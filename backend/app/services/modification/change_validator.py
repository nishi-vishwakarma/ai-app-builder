"""Static checks of a proposed modification (nothing is executed).

Judged against the file's state BEFORE the change, so pre-existing problems are
reported as warnings and only problems the change introduces are errors:

- syntax: Python (ast) and JS/TS/JSX/TSX (tree-sitter) must still parse
- JSON / TOML files must still parse
- deleted files must not still be imported by remaining files
- Alembic migrations must extend the current head (no unknown parent, no second head, no duplicate id)
- no new hard-coded secrets
- warnings: newly imported third-party packages that no dependency file declares
"""

from __future__ import annotations

import ast
import dataclasses
import json
import re
import tomllib
from collections import defaultdict
from pathlib import PurePosixPath
from typing import Any

from app.services.code_analysis.code_analyzer import FileAnalysis, analyze_file
from app.services.code_analysis.code_indexer import IndexResult
from app.services.generation.code_checks import check_code
from app.services.generation.inline_handlers import check_inline_handlers
from app.services.code_analysis.dependency_analyzer import internal_import_graph, package_mains, parse_manifests
from app.services.code_analysis.project_scanner import ScannedFile
from app.services.generation.project_validator import (
    EXTRAS_PROVIDE,
    IMPORT_TO_DISTS,
    NODE_BUILTINS,
    PY_STDLIB,
    SECRET_PATTERNS,
    TRANSITIVE_IMPORTS,
    normalize_dist,
)

JSONC_NAMES = ("tsconfig", "jsconfig", ".eslintrc", "devcontainer")


def _issue(severity: str, check: str, message: str, path: str | None = None) -> dict[str, Any]:
    return {"severity": severity, "check": check, "message": message, "file": path}


def _bare(spec: str) -> str:
    pieces = spec.split("/")
    return "/".join(pieces[:2]) if spec.startswith("@") else pieces[0]


def _alembic_ids(text: str) -> tuple[str | None, list[str]] | None:
    """(revision, down_revisions) of an Alembic migration script, or None if it is not one."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    values: dict[str, ast.AST] = {}
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        for target in targets:
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision") and node.value is not None:
                values[target.id] = node.value
    if "revision" not in values or "down_revision" not in values:
        return None
    revision = values["revision"].value if isinstance(values["revision"], ast.Constant) else None
    down = values["down_revision"]
    if isinstance(down, ast.Constant):
        downs = [down.value] if isinstance(down.value, str) else []
    elif isinstance(down, (ast.Tuple, ast.List)):
        downs = [e.value for e in down.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    else:
        downs = []
    return revision, downs


def _alembic_checks(index: IndexResult, originals: dict[str, str | None], proposed: dict[str, str | None]) -> list[dict]:
    issues: list[dict[str, Any]] = []
    texts = {f.path: f.text for f in index.files if f.text is not None}
    folders: dict[str, dict[str, tuple[str | None, list[str]]]] = defaultdict(dict)
    for path, text in texts.items():
        if "/versions/" in f"/{path}" and path.endswith(".py") and path not in proposed:
            ids = _alembic_ids(text)
            if ids:
                folders[str(PurePosixPath(path).parent)][path] = ids
    for path, new in proposed.items():
        if new is None or not path.endswith(".py") or "/versions/" not in f"/{path}":
            continue
        ids = _alembic_ids(new)
        if ids is None or (originals.get(path) is not None and _alembic_ids(originals[path]) == ids):
            continue
        revision, downs = ids
        others = folders[str(PurePosixPath(path).parent)]
        known = {rev for rev, _ in others.values() if rev}
        parents = {d for _, ds in others.values() for d in ds}
        heads = sorted(known - parents)
        if revision in known:
            issues.append(_issue("error", "migrations", f"Revision id '{revision}' is already used by another "
                                 "migration; choose a new unique id", path))
        missing = [d for d in downs if d not in known]
        if missing:
            issues.append(_issue("error", "migrations", f"down_revision {missing} does not exist; the current head "
                                 f"is {heads}", path))
        elif known and not downs:
            issues.append(_issue("error", "migrations", f"down_revision is empty but migrations exist; set it to the "
                                 f"current head {heads}", path))
        elif set(downs) & (parents - set(heads)) or (heads and not set(downs) & set(heads)):
            issues.append(_issue("error", "migrations", f"This migration does not extend the current head and would "
                                 f"create a second head; set down_revision = {heads[0]!r}" if len(heads) == 1 else
                                 f"set down_revision to the current head(s) {heads}", path))
        others[path] = ids  # several new migrations must chain onto each other
    return issues


def validate_changes(
    index: IndexResult,
    originals: dict[str, str | None],
    proposed: dict[str, str | None],
) -> dict[str, Any]:
    """``originals``/``proposed``: path -> text (None = absent). Returns a report with ``passed``."""
    issues: list[dict[str, Any]] = []
    after_analyses: dict[str, FileAnalysis] = {}
    before_analyses: dict[str, FileAnalysis] = {}

    for path, new in proposed.items():
        old = originals.get(path)
        if new is None:
            continue
        after = analyze_file(path, new)
        before = analyze_file(path, old) if old is not None else None
        after_analyses[path] = after
        if before is not None:
            before_analyses[path] = before
        if after.parse_status == "syntax_error":
            if before is not None and before.parse_status == "syntax_error":
                issues.append(_issue("warning", "syntax", f"Syntax error was already present: {after.error}", path))
            else:
                issues.append(_issue("error", "syntax", f"The change introduces a syntax error: {after.error}", path))
        else:
            # Mistakes that parse but stop the code when it runs (an undefined name, a const changed later, ...).
            # Only what the change adds is an error; one that was already there is reported as a warning.
            had = {_without_lines(p) for p in _code_problems(path, old)} if old is not None else set()
            for problem in _code_problems(path, new):
                if _without_lines(problem) in had:
                    issues.append(_issue("warning", "names", f"Already in the code before: {problem}", path))
                else:
                    issues.append(_issue("error", "names", f"The change makes the code stop when it runs: {problem}",
                                         path))
        name = PurePosixPath(path).name.lower()
        if name.endswith(".json") and not name.startswith(JSONC_NAMES):
            try:
                json.loads(new)
            except json.JSONDecodeError as exc:
                issues.append(_issue("error", "json", f"Invalid JSON: {exc.msg} (line {exc.lineno})", path))
        if name.endswith(".toml"):
            try:
                tomllib.loads(new)
            except tomllib.TOMLDecodeError as exc:
                issues.append(_issue("error", "toml", f"Invalid TOML: {exc}", path))
        for pattern in SECRET_PATTERNS:
            if pattern.search(new) and not (old and pattern.search(old)):
                issues.append(_issue("error", "security", "Adds what looks like a hard-coded secret; "
                                     "read it from an environment variable instead", path))
                break

    # ---- inline handlers (onclick="name()") the page can't reach, in the files the change writes. One that was
    # already there counts too: the change copies it, and the AI can fix it while it is changing the file.
    pages = {f.path: f.text for f in index.files if f.text is not None
             and f.path.lower().endswith((".html", ".htm", ".js", ".mjs", ".cjs"))}
    pages.update({p: t for p, t in proposed.items() if t is not None and p.lower().endswith(
        (".html", ".htm", ".js", ".mjs", ".cjs"))})
    for gone in [p for p, t in proposed.items() if t is None]:
        pages.pop(gone, None)
    written = {p for p, t in proposed.items() if t is not None}
    for found in check_inline_handlers(pages):
        if found.file in written:
            issues.append(_issue("error", "pages", found.message, found.file))

    # ---- dependency declarations after the change
    files_after: list[ScannedFile] = []
    for f in index.files:
        if f.path in proposed:
            if proposed[f.path] is not None:
                files_after.append(dataclasses.replace(f, text=proposed[f.path]))
        else:
            files_after.append(f)
    known = {f.path for f in index.files}
    for path, new in proposed.items():
        if new is not None and path not in known:
            files_after.append(ScannedFile(path=path, language="", category="dependency" if PurePosixPath(
                path).name in ("requirements.txt", "package.json", "pyproject.toml") else "source",
                size=len(new), lines=new.count("\n"), sha1="", text=new))
    manifests = parse_manifests([f for f in files_after if f.category == "dependency" or PurePosixPath(
        f.path).name in ("requirements.txt", "package.json", "pyproject.toml", "Pipfile")])
    py_declared = {normalize_dist(d) for m in manifests if m.ecosystem == "python"
                   for d in m.dependencies + m.dev_dependencies}
    for (dist, _extra), provided in EXTRAS_PROVIDE.items():
        if dist in py_declared:
            py_declared |= provided
    py_transitive = {imp for dist, imps in TRANSITIVE_IMPORTS.items() if dist in py_declared for imp in imps}
    node_declared = {d for m in manifests if m.ecosystem == "node" for d in m.dependencies + m.dev_dependencies}
    all_paths = {f.path for f in files_after}
    local_tops = {p.split("/")[0].removesuffix(".py") for p in all_paths} | {
        part.removesuffix(".py") for p in all_paths for part in p.split("/")}

    for path, after in after_analyses.items():
        before_imports = set(before_analyses[path].imports) if path in before_analyses else set()
        for imp in sorted(set(after.imports) - before_imports):
            if path.endswith(".py"):
                if imp.startswith("."):
                    continue
                top = imp.split(".")[0]
                if top in PY_STDLIB or top in local_tops:
                    continue
                dists = {normalize_dist(top)} | {normalize_dist(d) for d in IMPORT_TO_DISTS.get(top, ())}
                if dists & py_declared:
                    continue
                if top in py_transitive:
                    issues.append(_issue("warning", "dependencies", f"Imports '{top}', which is only installed "
                                         "indirectly; declare it explicitly", path))
                elif py_declared or manifests:
                    issues.append(_issue("warning", "dependencies", f"Imports '{top}', which no dependency file "
                                         "declares; add it to the requirements", path))
            elif path.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")):
                if imp.startswith((".", "/", "@/", "~/", "#")) or ":" in imp.split("/")[0]:
                    continue
                package = _bare(imp)
                if package in NODE_BUILTINS or package.removeprefix("node:") in NODE_BUILTINS:
                    continue
                if node_declared and package not in node_declared:
                    issues.append(_issue("warning", "dependencies", f"Imports '{package}', which package.json "
                                         "does not declare; add it to the dependencies", path))

    issues += _alembic_checks(index, originals, proposed)

    # ---- deleted files that remaining files still import
    deleted = {p for p, new in proposed.items() if new is None and originals.get(p) is not None}
    if deleted:
        combined = {p: a for p, a in index.analyses.items() if p not in proposed}
        combined.update(after_analyses)
        for p in deleted:
            combined[p] = index.analyses.get(p) or FileAnalysis()
        graph = internal_import_graph(combined, package_mains(index.files))
        for importer, targets in graph.items():
            if importer in deleted:
                continue
            for target in targets:
                if target in deleted:
                    issues.append(_issue("error", "deletion", f"Still imports '{target}', which this change deletes",
                                         importer))

    errors = [i for i in issues if i["severity"] == "error"]
    return {
        "passed": not errors,
        "errors": errors,
        "warnings": [i for i in issues if i["severity"] == "warning"],
        "checked_files": sorted(proposed),
        "executed": False,
        "note": "Static checks only; tests are executed by the isolated runner (Phase 5).",
    }


def _code_problems(path: str, text: str) -> list[str]:
    check = check_code(path, text)
    return check.problems + check.mistakes


def _without_lines(problem: str) -> str:
    return re.sub(r"\bline \d+", "line", problem)


def problems_by_file(report: dict[str, Any], texts: dict[str, str | None] | None = None) -> dict[str, list[str]]:
    """Each file's problems, for the AI to fix. With ``texts`` (path -> content), a problem that names a line also
    shows the code around it: small models cannot count lines, so "line 40" alone does not tell them where to look."""
    out: dict[str, list[str]] = {}
    for issue in report["errors"]:
        if issue["file"]:
            text = (texts or {}).get(issue["file"])
            out.setdefault(issue["file"], []).append(
                f"[{issue['check']}] {issue['message']}" + (_code_around(text, issue["message"]) if text else ""))
    return out


def _code_around(text: str, message: str, before: int = 3, after: int = 2) -> str:
    match = re.search(r"\bline (\d+)", message)
    lines = text.split("\n")
    if not match or not 1 <= int(match.group(1)) <= len(lines):
        return ""
    number = int(match.group(1))
    shown = [f"{'>>' if n == number else '  '} {n:4d} | {lines[n - 1]}"
             for n in range(max(1, number - before), min(len(lines), number + after) + 1)]
    return (f"\n  The code around line {number} (marked >>; the mistake may also be just before it):\n"
            + "\n".join("    " + s for s in shown))
