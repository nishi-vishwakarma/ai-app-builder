"""Static validation of a generated project.

Nothing here executes generated code:

* Python is compiled (``compile`` without ``exec``) and analysed with ``ast``.
* JavaScript is checked with ``node --check``, which parses without running.
* Imports are resolved against the project's own files and its declared
  dependency manifests (requirements.txt / pyproject.toml / package.json).
* HTML asset references, CSS brace balance and JSON syntax are checked.
* Dependency manifests are checked for non-registry sources (git, URLs, paths).

Test *execution* belongs to the sandboxed execution engine (Phase 5); here,
test suites are only detected and reported.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

from app.services.code_analysis import tree_sitter_support
from app.services.generation.code_checks import check_code
from app.services.generation.inline_handlers import check_inline_handlers
from app.services.generation.page_checks import check_pages
from app.schemas.generation import (
    TestDiscovery,
    ValidationCheck,
    ValidationIssue,
    ValidationReport,
    check_node_dependency,
    check_python_requirement,
)
from app.utils.file_utils import iter_project_files
from app.utils.language_detector import detect_language

MAX_VALIDATED_FILE_BYTES = 1_000_000
MAY_BE_EMPTY = {"__init__.py", ".gitkeep", "py.typed", ".nojekyll"}

# ---- Python dependency knowledge -----------------------------------------------------------

# import name -> acceptable distribution names (normalised).
IMPORT_TO_DISTS: dict[str, set[str]] = {
    "jwt": {"pyjwt"}, "yaml": {"pyyaml"}, "PIL": {"pillow"}, "sklearn": {"scikit-learn"},
    "bs4": {"beautifulsoup4"}, "dotenv": {"python-dotenv"}, "jose": {"python-jose"},
    "multipart": {"python-multipart"}, "cv2": {"opencv-python", "opencv-python-headless"},
    "dateutil": {"python-dateutil"}, "attr": {"attrs"}, "magic": {"python-magic"},
    "serial": {"pyserial"}, "Crypto": {"pycryptodome"}, "OpenSSL": {"pyopenssl"},
    "docx": {"python-docx"}, "pptx": {"python-pptx"}, "slugify": {"python-slugify"},
    "psycopg2": {"psycopg2", "psycopg2-binary"}, "MySQLdb": {"mysqlclient"},
    "google": {"google-generativeai", "google-genai", "protobuf", "google-api-python-client"},
    "werkzeug": {"werkzeug"}, "jinja2": {"jinja2"}, "markupsafe": {"markupsafe"},
}

# distribution -> import names it brings in transitively (imports of these are
# only warnings: they work, but relying on an indirect dependency is fragile).
TRANSITIVE_IMPORTS: dict[str, set[str]] = {
    "fastapi": {"starlette", "pydantic", "pydantic_core", "typing_extensions", "anyio", "annotated_types"},
    "flask": {"werkzeug", "jinja2", "click", "itsdangerous", "markupsafe", "blinker"},
    "uvicorn": {"h11", "click"},
    "requests": {"urllib3", "idna", "certifi", "charset_normalizer"},
    "httpx": {"httpcore", "anyio", "idna", "certifi", "sniffio", "h11"},
    "pytest": {"_pytest", "pluggy", "iniconfig", "packaging"},
    "sqlmodel": {"sqlalchemy", "pydantic"},
    "flask-sqlalchemy": {"sqlalchemy"},
    "pydantic": {"pydantic_core", "typing_extensions", "annotated_types"},
    "pydantic-settings": {"pydantic", "dotenv"},
    "python-jose": {"ecdsa", "rsa", "pyasn1"},
    "email-validator": {"dns", "idna"},
}

# (distribution, extra) -> distributions the extra installs.
EXTRAS_PROVIDE: dict[tuple[str, str], set[str]] = {
    ("pydantic", "email"): {"email-validator"},
    ("uvicorn", "standard"): {"uvloop", "httptools", "websockets", "watchfiles", "python-dotenv", "pyyaml"},
    ("fastapi", "standard"): {"uvicorn", "httpx", "jinja2", "python-multipart", "email-validator"},
    ("fastapi", "all"): {"uvicorn", "httpx", "jinja2", "python-multipart", "email-validator", "pyyaml"},
    ("passlib", "bcrypt"): {"bcrypt"},
    ("python-jose", "cryptography"): {"cryptography"},
}

PY_STDLIB = set(sys.stdlib_module_names) | {"__future__"}

NODE_BUILTINS = {
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram",
    "diagnostics_channel", "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module",
    "net", "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline", "repl", "stream",
    "string_decoder", "sys", "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi",
    "worker_threads", "zlib", "test",
}
JS_EXTENSIONS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".json", ".vue", ".svelte", ".css")
JS_SOURCE_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts")

SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"gsk_[0-9A-Za-z]{30,}"),
    re.compile(r"sk-(?:or-|proj-|ant-)?[0-9A-Za-z_\-]{30,}"),
    re.compile(r"gh[pousr]_[0-9A-Za-z]{30,}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]


def normalize_dist(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


# ---- data collected while scanning --------------------------------------------------------------


@dataclass
class _Ctx:
    root: Path
    files: dict[str, Path]  # rel posix path -> absolute path
    issues: list[ValidationIssue] = field(default_factory=list)
    checks: dict[str, ValidationCheck] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    py_trees: dict[str, ast.Module] = field(default_factory=dict)

    def add(self, severity: str, check: str, message: str, file: str | None = None, line: int | None = None) -> None:
        self.issues.append(ValidationIssue(severity=severity, check=check, file=file, line=line, message=message))

    def text(self, rel: str) -> str | None:
        if rel not in self.texts:
            path = self.files.get(rel)
            if path is None:
                return None
            if path.stat().st_size > MAX_VALIDATED_FILE_BYTES:
                return None
            self.texts[rel] = path.read_bytes().decode("utf-8", errors="replace")
        return self.texts[rel]


def _parent_parts(rel: str) -> tuple[str, ...]:
    return tuple(PurePosixPath(rel).parent.parts) if "/" in rel else ()


# ---- Python ------------------------------------------------------------------------------------------


class _PythonIndex:
    """Which dotted module paths exist in the project, and what names they define."""

    def __init__(self, ctx: _Ctx):
        self.ctx = ctx
        self.modules: dict[tuple[str, ...], str | None] = {}  # parts -> file (None for namespace dirs)
        for rel in ctx.files:
            if not rel.endswith(".py"):
                continue
            parts = tuple(rel[:-3].split("/"))
            if parts[-1] == "__init__":
                self.modules[parts[:-1]] = rel
            else:
                self.modules[parts] = rel
            for i in range(1, len(parts)):
                self.modules.setdefault(parts[:i], None)
        self.modules.pop((), None)
        self._names: dict[str, set[str] | None] = {}

    def defined_names(self, rel: str) -> set[str] | None:
        """Top-level names of a module; None if they cannot be determined statically."""
        if rel in self._names:
            return self._names[rel]
        tree = self.ctx.py_trees.get(rel)
        names: set[str] | None = None
        if tree is not None:
            names = set()
            dynamic = False

            def visit(body: list[ast.stmt]) -> None:
                nonlocal dynamic
                for node in body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        names.add(node.name)
                        if node.name == "__getattr__":
                            dynamic = True
                    elif isinstance(node, ast.Assign):
                        for target in node.targets:
                            for sub in ast.walk(target):
                                if isinstance(sub, ast.Name):
                                    names.add(sub.id)
                    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
                        names.add(node.target.id)
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            names.add(alias.asname or alias.name.split(".")[0])
                    elif isinstance(node, ast.ImportFrom):
                        for alias in node.names:
                            if alias.name == "*":
                                dynamic = True
                            names.add(alias.asname or alias.name)
                    elif isinstance(node, (ast.If, ast.Try, ast.With)):
                        visit(node.body)
                        visit(getattr(node, "orelse", []))
                        visit(getattr(node, "finalbody", []))
                        for handler in getattr(node, "handlers", []):
                            visit(handler.body)
                    elif isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name):
                        names.add(node.name.id)

            visit(tree.body)
            if dynamic:
                names = None
        self._names[rel] = names
        return names

    def submodule_or_name_exists(self, module: tuple[str, ...], name: str) -> bool | None:
        if module + (name,) in self.modules:
            return True
        file = self.modules.get(module)
        if file is None:  # namespace package without __init__: only submodules are importable
            return False
        names = self.defined_names(file)
        if names is None:
            return None
        return name in names


def _python_syntax(ctx: _Ctx, rel: str) -> None:
    text = ctx.text(rel)
    if text is None:
        return
    try:
        compile(text, rel, "exec", dont_inherit=True)  # parses + compiles; never executes
        ctx.py_trees[rel] = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        ctx.add("error", "syntax", f"Python syntax error: {exc.msg}", rel, exc.lineno)
    except ValueError as exc:  # e.g. null bytes
        ctx.add("error", "syntax", f"Python source is invalid: {exc}", rel)


@dataclass
class _PyDeclared:
    dists: set[str]
    manifest_files: list[str]


def _python_declared(ctx: _Ctx) -> _PyDeclared:
    dists: set[str] = set()
    manifests: list[str] = []

    def add_requirement(spec: str, source: str, line: int | None) -> None:
        try:
            check_python_requirement(spec)
        except ValueError as exc:
            ctx.add("error", "dependencies", str(exc), source, line)
            return
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]+)\])?", spec)
        if not match:
            return
        dist = normalize_dist(match.group(1))
        dists.add(dist)
        for extra in (match.group(2) or "").split(","):
            dists.update(EXTRAS_PROVIDE.get((dist, extra.strip().lower()), set()))

    for rel in ctx.files:
        name = PurePosixPath(rel).name.lower()
        if name.startswith("requirements") and name.endswith(".txt"):
            manifests.append(rel)
            for number, raw in enumerate((ctx.text(rel) or "").splitlines(), start=1):
                line = raw.split("#", 1)[0].strip()
                if not line:
                    continue
                if line.startswith(("-r ", "--requirement ", "-c ", "--constraint ")):
                    continue  # includes another local requirements file; it is scanned on its own
                if line.startswith("-") or "://" in line or line.startswith((".", "/")) or " @ " in line:
                    ctx.add("error", "dependencies", f"Non-registry or option line is not allowed: '{line}'", rel, number)
                    continue
                add_requirement(line.split(";")[0].strip(), rel, number)
        elif name == "pyproject.toml":
            manifests.append(rel)
            try:
                data = tomllib.loads(ctx.text(rel) or "")
            except tomllib.TOMLDecodeError as exc:
                ctx.add("error", "syntax", f"Invalid TOML: {exc}", rel)
                continue
            project = data.get("project", {})
            specs = list(project.get("dependencies", []))
            for group in project.get("optional-dependencies", {}).values():
                specs.extend(group)
            for group in data.get("dependency-groups", {}).values():
                specs.extend(s for s in group if isinstance(s, str))
            for spec in specs:
                add_requirement(str(spec).split(";")[0].strip(), rel, None)
    return _PyDeclared(dists, manifests)


def _inside_try(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    current = parents.get(node)
    while current is not None:
        if isinstance(current, ast.Try):
            return True
        if isinstance(current, ast.If):
            test = current.test
            if (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            ):
                return True
        current = parents.get(current)
    return False


# Modules that import an optional package only when they are themselves imported: declaring the
# framework is not enough. (Starlette's test client, which FastAPI re-exports, needs httpx2 or httpx;
# seen live as a "collection failure" of a generated project's tests.)
NEEDS_AT_IMPORT: dict[tuple[str, ...], tuple[set[str], str]] = {
    ("fastapi", "testclient"): ({"httpx", "httpx2"}, "httpx2"),
    ("starlette", "testclient"): ({"httpx", "httpx2"}, "httpx2"),
}


def _python_imports(ctx: _Ctx, index: _PythonIndex, declared: _PyDeclared) -> None:
    transitive: set[str] = set()
    for dist in declared.dists:
        transitive |= TRANSITIVE_IMPORTS.get(dist, set())

    for rel, tree in ctx.py_trees.items():
        importer_dir = _parent_parts(rel)
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

        def resolve_absolute(dotted: tuple[str, ...]) -> tuple[str, ...] | None:
            """Find a root (the importer's dir or any ancestor) under which ``dotted[0]`` is local."""
            for depth in range(len(importer_dir), -1, -1):
                root = importer_dir[:depth]
                if root + dotted[:1] in index.modules:
                    return root
            return None

        def check_third_party(top: str, line: int, soft: bool) -> None:
            if top in PY_STDLIB:
                return
            candidates = IMPORT_TO_DISTS.get(top, set()) | {normalize_dist(top)}
            if candidates & declared.dists:
                return
            if top in transitive:
                ctx.add("warning", "dependencies",
                        f"'{top}' is only available as an indirect dependency; declare it explicitly", rel, line)
                return
            where = declared.manifest_files[0] if declared.manifest_files else "requirements.txt"
            ctx.add("warning" if soft else "error", "dependencies",
                    f"Third-party module '{top}' is imported by {rel} but not declared in {where}",
                    where if not soft else rel, line)

        def check_local(root: tuple[str, ...], dotted: tuple[str, ...], names: list[str], line: int) -> None:
            module = root + dotted
            if module not in index.modules:
                ctx.add("error", "imports", f"Local module '{'.'.join(dotted)}' does not exist", rel, line)
                return
            for name in names:
                if name == "*":
                    continue
                exists = index.submodule_or_name_exists(module, name)
                if exists is False:
                    ctx.add("error", "imports",
                            f"'{name}' is not defined in local module '{'.'.join(dotted) or '.'}'", rel, line)

        for node in ast.walk(tree):
            soft = _inside_try(node, parents)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    dotted = tuple(alias.name.split("."))
                    root = resolve_absolute(dotted)
                    if root is not None:
                        check_local(root, dotted, [], node.lineno)
                    else:
                        check_third_party(dotted[0], node.lineno, soft)
            elif isinstance(node, ast.ImportFrom):
                names = [a.name for a in node.names]
                if node.level:
                    base = importer_dir  # a module's package (also for __init__.py) is its directory
                    if node.level - 1 > len(base):
                        ctx.add("error", "imports", "Relative import goes above the project root", rel, node.lineno)
                        continue
                    base = base[: len(base) - (node.level - 1)]
                    dotted = tuple(node.module.split(".")) if node.module else ()
                    if not dotted:
                        for name in names:
                            if name != "*" and index.submodule_or_name_exists(base, name) is False:
                                ctx.add("error", "imports", f"Relative import '{name}' does not exist", rel, node.lineno)
                        continue
                    check_local(base, dotted, names, node.lineno)
                else:
                    dotted = tuple((node.module or "").split("."))
                    root = resolve_absolute(dotted)
                    if root is not None:
                        check_local(root, dotted, names, node.lineno)
                    else:
                        check_third_party(dotted[0], node.lineno, soft)
            if isinstance(node, (ast.Import, ast.ImportFrom)) and not getattr(node, "level", 0):
                modules = [tuple(a.name.split(".")) for a in node.names] if isinstance(node, ast.Import) else [
                    tuple((node.module or "").split("."))]
                for module in modules:
                    need = NEEDS_AT_IMPORT.get(module[:2])
                    if need and not (need[0] & declared.dists):
                        where = declared.manifest_files[0] if declared.manifest_files else "requirements.txt"
                        ctx.add("warning" if soft else "error", "dependencies",
                                f"'{'.'.join(module[:2])}' needs the '{need[1]}' package; declare it in {where}",
                                where if not soft else rel, node.lineno)


# ---- JavaScript / TypeScript ---------------------------------------------------------------------------

_JS_IMPORT_PATTERNS = [
    re.compile(r"""\b(?:import|export)\s+(?:type\s+)?[^'";]*?\bfrom\s*['"]([^'"\n]+)['"]"""),
    re.compile(r"""\bimport\s*['"]([^'"\n]+)['"]"""),
    re.compile(r"""\brequire\(\s*['"]([^'"\n]+)['"]\s*\)"""),
    re.compile(r"""\bimport\(\s*['"]([^'"\n]+)['"]\s*\)"""),
]


def _strip_js_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), text, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", text)


def _package_json_for(ctx: _Ctx, rel: str) -> tuple[str | None, dict | None]:
    parts = _parent_parts(rel)
    for depth in range(len(parts), -1, -1):
        candidate = "/".join((*parts[:depth], "package.json"))
        if candidate in ctx.files:
            try:
                data = json.loads(ctx.text(candidate) or "{}")
            except ValueError:
                return candidate, None
            return candidate, data if isinstance(data, dict) else None
    return None, None


def _web_root(ctx: _Ctx, rel: str) -> tuple[str, ...]:
    """Directory that '/'-prefixed imports resolve from (Vite convention: where index.html / package.json is)."""
    parts = _parent_parts(rel)
    for depth in range(len(parts), -1, -1):
        prefix = parts[:depth]
        if any("/".join((*prefix, marker)) in ctx.files for marker in ("index.html", "package.json")):
            return prefix
    return ()


def _resolve_relative(ctx: _Ctx, base: tuple[str, ...], spec: str) -> bool:
    spec = spec.split("?")[0].split("#")[0]
    parts = list(base)
    for piece in spec.split("/"):
        if piece in ("", "."):
            continue
        if piece == "..":
            if not parts:
                return False
            parts.pop()
        else:
            parts.append(piece)
    target = "/".join(parts)
    candidates = [target] + [target + ext for ext in JS_EXTENSIONS] + [f"{target}/index{ext}" for ext in JS_EXTENSIONS]
    return any(c in ctx.files for c in candidates)


def _bare_package(spec: str) -> str:
    pieces = spec.split("/")
    return "/".join(pieces[:2]) if spec.startswith("@") else pieces[0]


def _js_imports(ctx: _Ctx, rel: str) -> None:
    text = ctx.text(rel)
    if text is None:
        return
    clean = _strip_js_comments(text)
    pkg_path, pkg = _package_json_for(ctx, rel)
    declared: set[str] = set()
    if pkg:
        for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            section = pkg.get(key) or {}
            if isinstance(section, dict):
                declared |= set(section)
    seen: set[str] = set()
    for pattern in _JS_IMPORT_PATTERNS:
        for match in pattern.finditer(clean):
            spec = match.group(1).strip()
            if spec in seen:
                continue
            seen.add(spec)
            line = clean.count("\n", 0, match.start()) + 1
            if spec.startswith(("http://", "https://", "//")):
                ctx.add("warning", "imports", f"Loads code from an external URL: {spec}", rel, line)
            elif spec.startswith(("./", "../")) or spec in (".", ".."):
                if not _resolve_relative(ctx, _parent_parts(rel), spec):
                    ctx.add("error", "imports", f"Relative import '{spec}' does not resolve to a project file", rel, line)
            elif spec.startswith("/"):
                if not _resolve_relative(ctx, _web_root(ctx, rel), spec):
                    ctx.add("error", "imports", f"Import '{spec}' does not resolve to a project file", rel, line)
            elif spec.startswith(("@/", "~/", "#")):
                ctx.add("warning", "imports", f"Path alias '{spec}' was not verified", rel, line)
            elif spec.startswith("node:") or _bare_package(spec) in NODE_BUILTINS:
                continue
            else:
                package = _bare_package(spec)
                if pkg_path is None:
                    ctx.add("error", "dependencies",
                            f"Package '{package}' is imported but the project has no package.json", rel, line)
                elif package not in declared:
                    ctx.add("error", "dependencies",
                            f"Package '{package}' is imported by {rel} but not declared in {pkg_path}", pkg_path, None)


def _node_check(ctx: _Ctx, rel: str, node: str, timeout: float) -> None:
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("NODE_OPTIONS",)}
    try:
        proc = subprocess.run(
            [node, "--check", str(ctx.files[rel])],
            capture_output=True, text=True, timeout=timeout, cwd=ctx.root, env=env,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        ctx.add("warning", "syntax", "Syntax check timed out", rel)
        return
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout).strip()
        line_match = re.search(r":(\d+)\s*$", output.splitlines()[0]) if output else None
        message = next((ln.strip() for ln in output.splitlines() if "Error" in ln), output[-300:])
        ctx.add("error", "syntax", f"JavaScript syntax error: {message}", rel, int(line_match.group(1)) if line_match else None)


def _tree_sitter_syntax(ctx: _Ctx, rel: str) -> None:
    """JSX / TypeScript / TSX (and JS when Node.js is absent) via Tree-sitter. Parsing only."""
    text = ctx.text(rel)
    if text is None:
        return
    tree = tree_sitter_support.parse(rel, text.encode("utf-8"))
    if tree is None:
        return
    error = tree_sitter_support.first_error(tree)
    if error:
        ctx.add("error", "syntax", f"Syntax error ({error[1]})", rel, error[0])


# ---- HTML / CSS / JSON ------------------------------------------------------------------------------------


class _RefCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[tuple[str, str, int]] = []  # (kind, url, line)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: v or "" for k, v in attrs}
        line = self.getpos()[0]
        if tag == "script" and values.get("src"):
            self.refs.append(("script", values["src"], line))
        elif tag == "link" and values.get("href"):
            rel = values.get("rel", "").lower()
            kind = "stylesheet" if "stylesheet" in rel or "modulepreload" in rel else "asset"
            self.refs.append((kind, values["href"], line))
        elif tag in ("img", "source") and values.get("src"):
            self.refs.append(("asset", values["src"], line))


def _html(ctx: _Ctx, rel: str) -> None:
    text = ctx.text(rel)
    if text is None:
        return
    collector = _RefCollector()
    try:
        collector.feed(text)
        collector.close()
    except Exception as exc:  # html.parser is lenient; this is unusual
        ctx.add("error", "syntax", f"HTML could not be parsed: {exc}", rel)
        return
    if "<html" not in text.lower() and rel.lower().endswith("index.html"):
        ctx.add("warning", "structure", "index.html has no <html> element", rel)
    for kind, url, line in collector.refs:
        if re.match(r"^(?:[a-z]+:|//|#)", url, re.I) or "{{" in url or "{%" in url:
            continue  # external, data:, mailto:, anchors, template expressions
        base = _web_root(ctx, rel) if url.startswith("/") else _parent_parts(rel)
        # A backend that serves static/ at /static (FastAPI StaticFiles, Express static) makes "/static/x.css"
        # a path from the project root, not from the folder index.html is in.
        if not _resolve_relative(ctx, base, url) and not (url.startswith("/") and _resolve_relative(ctx, (), url)):
            severity = "warning" if kind == "asset" else "error"
            ctx.add(severity, "imports", f"Referenced {kind} '{url}' does not exist in the project", rel, line)


def _css(ctx: _Ctx, rel: str) -> None:
    text = ctx.text(rel)
    if text is None:
        return
    clean = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    clean = re.sub(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'", "''", clean)
    depth = 0
    for number, line in enumerate(clean.splitlines(), start=1):
        for char in line:
            depth += (char == "{") - (char == "}")
            if depth < 0:
                ctx.add("error", "syntax", "Unbalanced '}' in CSS", rel, number)
                return
    if depth != 0:
        ctx.add("error", "syntax", "Unclosed '{' in CSS", rel)


def _json(ctx: _Ctx, rel: str) -> None:
    text = ctx.text(rel)
    if text is None:
        return
    lowered = rel.lower()
    if lowered.endswith(("tsconfig.json", "jsconfig.json")) or "/.vscode/" in f"/{lowered}":
        return  # JSON-with-comments files
    try:
        data = json.loads(text)
    except ValueError as exc:
        ctx.add("error", "syntax", f"Invalid JSON: {exc}", rel, getattr(exc, "lineno", None))
        return
    if PurePosixPath(rel).name == "package.json":
        if not isinstance(data, dict):
            ctx.add("error", "syntax", "package.json must be a JSON object", rel)
            return
        for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            section = data.get(key) or {}
            if not isinstance(section, dict):
                ctx.add("error", "dependencies", f"'{key}' must be an object", rel)
                continue
            for name, version in section.items():
                try:
                    check_node_dependency(str(name), str(version))
                except ValueError as exc:
                    ctx.add("error", "dependencies", str(exc), rel)
        for script, command in (data.get("scripts") or {}).items():
            if isinstance(command, str) and re.search(r"\b(curl|wget|Invoke-WebRequest|iwr|powershell)\b", command, re.I):
                ctx.add("warning", "security", f"npm script '{script}' downloads or runs shell code: {command}", rel)
        for hook in ("preinstall", "install", "postinstall"):
            if hook in (data.get("scripts") or {}):
                ctx.add("warning", "security", f"npm '{hook}' script runs automatically on install", rel)


# ---- tests and secrets -----------------------------------------------------------------------------------------


def _names(ctx: _Ctx) -> None:
    """Names used but defined nowhere (a crash when the code runs), in Python and plain JavaScript files."""
    for rel in sorted(ctx.files):
        if not rel.lower().endswith((".py", ".js", ".mjs", ".cjs")):
            continue
        text = ctx.text(rel)
        if text is None:
            continue
        check = check_code(rel, text)
        for problem in check.problems + check.mistakes:
            if "syntax error" not in problem:  # reported by the syntax check already
                line = re.search(r"on line (\d+)", problem)
                ctx.add("error", "names", problem, rel, int(line.group(1)) if line else None)


def _pages(ctx: _Ctx) -> None:
    """The ids, classes and table columns a page's script uses must exist in the page (page_checks)."""
    texts = {rel: ctx.text(rel) for rel in ctx.files if rel.lower().endswith((".html", ".htm", ".js", ".mjs", ".css"))}
    for issue in check_pages({rel: text for rel, text in texts.items() if text is not None}):
        ctx.add(issue.severity, "pages", issue.message, issue.file, issue.line)
    for found in check_inline_handlers({rel: text for rel, text in texts.items() if text is not None}):
        ctx.add("error", "pages", found.message, found.file, found.line)


def _discover_tests(ctx: _Ctx) -> TestDiscovery:
    detected: list[str] = []
    framework: str | None = None
    for rel in ctx.files:
        name = PurePosixPath(rel).name
        if rel.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
            detected.append(rel)
            framework = framework or "pytest"
        elif re.search(r"\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs)$", name):
            detected.append(rel)
            framework = framework or "javascript"
    for rel in ctx.files:
        if PurePosixPath(rel).name == "package.json":
            try:
                scripts = (json.loads(ctx.text(rel) or "{}") or {}).get("scripts") or {}
            except (ValueError, AttributeError):
                continue
            if isinstance(scripts, dict) and "test" in scripts:
                framework = framework or "npm test"
    return TestDiscovery(
        detected=sorted(detected),
        framework=framework,
        executed=False,
        note="Generated code is never run on the host during generation. Tests are executed by the "
        "isolated execution engine (Phase 5).",
    )


def _secrets(ctx: _Ctx) -> None:
    for rel in ctx.files:
        text = ctx.text(rel)
        if not text:
            continue
        for pattern in SECRET_PATTERNS:
            match = pattern.search(text)
            if match:
                line = text.count("\n", 0, match.start()) + 1
                ctx.add("warning", "security", "Possible hardcoded secret; read it from an environment variable", rel, line)
                break


# ---- entry point ----------------------------------------------------------------------------------------------------


def validate_project(
    root: Path,
    *,
    planned_files: list[str] | None = None,
    entry_point: str | None = None,
    command_timeout: float = 20.0,
) -> ValidationReport:
    files = dict(iter_project_files(root))
    ctx = _Ctx(root=root, files=files)

    # structure
    for rel in planned_files or []:
        if rel not in files:
            ctx.add("error", "structure", "Planned file was not created", rel)
        elif files[rel].stat().st_size == 0 and PurePosixPath(rel).name not in MAY_BE_EMPTY:
            ctx.add("error", "structure", "File is empty", rel)
    if entry_point and entry_point not in files:
        ctx.add("error", "structure", f"Entry point '{entry_point}' does not exist", entry_point)
    if not files:
        ctx.add("error", "structure", "The project contains no files")

    node = shutil.which("node")
    for rel in sorted(files):
        language = detect_language(rel)
        suffix = PurePosixPath(rel).suffix.lower()
        if files[rel].stat().st_size > MAX_VALIDATED_FILE_BYTES:
            ctx.add("warning", "structure", "File too large to validate", rel)
            continue
        if language == "python":
            _python_syntax(ctx, rel)
        elif suffix in (".js", ".mjs", ".cjs") and node:
            _node_check(ctx, rel, node, command_timeout)  # Node's own parser: most faithful for plain JS
        elif suffix in (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts"):
            _tree_sitter_syntax(ctx, rel)
        elif language == "json":
            _json(ctx, rel)
        elif language == "html":
            _html(ctx, rel)
        elif language == "css":
            _css(ctx, rel)
        elif language == "toml" and PurePosixPath(rel).name != "pyproject.toml":
            try:
                tomllib.loads(ctx.text(rel) or "")
            except tomllib.TOMLDecodeError as exc:
                ctx.add("error", "syntax", f"Invalid TOML: {exc}", rel)

    py_files = [rel for rel in files if rel.endswith(".py")]
    if py_files:
        declared = _python_declared(ctx)
        _python_imports(ctx, _PythonIndex(ctx), declared)
    for rel in files:
        if rel.endswith(JS_SOURCE_SUFFIXES):
            _js_imports(ctx, rel)
    _names(ctx)
    _pages(ctx)
    _secrets(ctx)

    def status_for(*names: str) -> ValidationCheck:
        found = [i for i in ctx.issues if i.check in names]
        errors = sum(1 for i in found if i.severity == "error")
        warnings = len(found) - errors
        state = "failed" if errors else "warning" if warnings else "passed"
        return ValidationCheck(name=names[0], status=state, detail=f"{errors} error(s), {warnings} warning(s)")

    checks = [status_for("structure"), status_for("syntax", "names"), status_for("imports"),
              status_for("dependencies"), status_for("pages"), status_for("security")]
    tests = _discover_tests(ctx)
    checks.append(ValidationCheck(
        name="tests",
        status="skipped",
        detail=(f"{len(tests.detected)} test file(s) detected; " if tests.detected else "No tests detected; ")
        + "execution happens in the isolated execution engine (Phase 5)",
    ))

    errors = [i for i in ctx.issues if i.severity == "error"]
    status = "failed" if errors else "passed_with_warnings" if ctx.issues else "passed"
    return ValidationReport(status=status, files_checked=len(files), checks=checks, issues=ctx.issues, tests=tests)
