"""Inline event handlers (``onclick="name(...)"``) that call a function the page cannot reach.

An inline handler runs in the page's global scope. A function defined inside another function (typically the
``DOMContentLoaded`` callback small models wrap everything in) or at the top of a module script is not global, so
the click quietly does nothing ("ReferenceError: name is not defined" in the console). Seen in apps built by
qwen2.5-coder:3b. Handlers are found in HTML files and in HTML written inside JavaScript strings
(``li.innerHTML = `<button onclick="deleteHabit(${i})">```).

Each finding is reported twice: where the handler is (to remove the attribute) and where the function is defined
(to attach it with ``addEventListener``), so whoever fixes either file knows what to do.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from app.services.code_analysis import tree_sitter_support as tsx

JS_SUFFIXES = (".js", ".mjs", ".cjs")
HTML_SUFFIXES = (".html", ".htm")
FIX = "use addEventListener in the script instead of an inline on... attribute"

# An on... attribute: preceded by a space or a quote (so not "el.onclick = ..." in code), then its value.
_HANDLER = re.compile(r"""(?<=[\s"'`])(on[a-z]+)\s*=\s*(\\?["'])(.*?)\2""", re.I | re.S)
_CALL = re.compile(r"\s*(?:return\s+)?([A-Za-z_$][\w$]*)\s*\(")
_SCRIPT = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.I | re.S)
_FUNCTION_NODES = ("function_declaration", "generator_function_declaration", "function_expression", "function",
                   "arrow_function", "method_definition", "generator_function")
_FUNCTION_VALUES = ("arrow_function", "function_expression", "function", "generator_function")


@dataclass
class HandlerIssue:
    file: str
    line: int
    message: str


@dataclass
class _Definition:
    file: str
    line: int
    reachable: bool  # global: an inline handler can call it
    why: str = ""


@dataclass
class _Handler:
    file: str
    line: int
    attribute: str
    name: str


def _text(node) -> str:  # noqa: ANN001
    return node.text.decode("utf-8", "replace") if node is not None and node.text is not None else ""


def _inside_function(node) -> bool:  # noqa: ANN001
    parent = node.parent
    while parent is not None:
        if parent.type in _FUNCTION_NODES:
            return True
        parent = parent.parent
    return False


def _definitions(path: str, source: str, *, module: bool, first_line: int = 0) -> dict[str, list[_Definition]]:
    tree = tsx.parse("file.js", source.encode("utf-8"))
    found: dict[str, list[_Definition]] = {}
    if tree is None:
        return found

    def add(name: str, node, reachable: bool, why: str) -> None:  # noqa: ANN001
        found.setdefault(name, []).append(_Definition(path, first_line + node.start_point[0] + 1, reachable, why))

    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        nested = _inside_function(node)
        why = "inside another function" if nested else "in a module script" if module else ""
        if node.type in ("function_declaration", "generator_function_declaration"):
            name = node.child_by_field_name("name")
            if name is not None:
                add(_text(name), node, not nested and not module, why)
        elif node.type == "variable_declarator":
            name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
            if name is not None and name.type == "identifier" and value is not None and value.type in _FUNCTION_VALUES:
                declaration = node.parent
                top = declaration is not None and (declaration.type == "variable_declaration" and not nested
                                                   or declaration.parent is not None
                                                   and declaration.parent.type == "program")
                add(_text(name), node, top and not module, why or "inside a block")
        elif node.type == "assignment_expression":  # window.name = ... makes it global from anywhere
            left = node.child_by_field_name("left")
            if left is not None and left.type == "member_expression":
                owner, prop = left.child_by_field_name("object"), left.child_by_field_name("property")
                if _text(owner) in ("window", "globalThis", "self") and prop is not None:
                    add(_text(prop), node, True, "")
    return found


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _handlers_in(path: str, text: str, first_line: int = 1) -> list[_Handler]:
    out = []
    for match in _HANDLER.finditer(text):
        call = _CALL.match(match.group(3))
        if call:
            out.append(_Handler(path, first_line + _line_of(text, match.start()) - 1, match.group(1).lower(),
                                call.group(1)))
    return out


def _js_string_handlers(path: str, source: str) -> list[_Handler]:
    tree = tsx.parse("file.js", source.encode("utf-8"))
    if tree is None:
        return []
    out: list[_Handler] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("string", "template_string"):
            text = _text(node)
            if "on" in text.lower() and "<" in text:
                out.extend(_handlers_in(path, " " + text, node.start_point[0] + 1))
            continue
        stack.extend(node.children)
    return out


def check_inline_handlers(files: dict[str, str]) -> list[HandlerIssue]:
    """Problems in ``files`` (path -> text: the project's HTML and JavaScript)."""
    modules: set[str] = set()
    handlers: list[_Handler] = []
    definitions: dict[str, list[_Definition]] = {}

    def merge(found: dict[str, list[_Definition]]) -> None:
        for name, items in found.items():
            definitions.setdefault(name, []).extend(items)

    for path, text in files.items():
        if not path.lower().endswith(HTML_SUFFIXES):
            continue
        scripts = list(_SCRIPT.finditer(text))
        outside = text
        for script in reversed(scripts):  # the page's own markup, without its inline scripts
            outside = outside[:script.start(2)] + "\n" * script.group(2).count("\n") + outside[script.end(2):]
        handlers.extend(_handlers_in(path, outside))
        for script in scripts:
            attributes = script.group(1)
            is_module = re.search(r"""type\s*=\s*["']?module""", attributes, re.I) is not None
            src = re.search(r"""src\s*=\s*["']([^"']+)""", attributes, re.I)
            if src:
                if is_module:
                    modules.add(PurePosixPath(src.group(1).split("?")[0]).name)
                continue
            first = _line_of(text, script.start(2)) - 1
            merge(_definitions(path, script.group(2), module=is_module, first_line=first))
            handlers.extend(_Handler(h.file, h.line + first, h.attribute, h.name)
                            for h in _js_string_handlers(path, script.group(2)))
    for path, text in files.items():
        if path.lower().endswith(JS_SUFFIXES):
            module = path.lower().endswith(".mjs") or PurePosixPath(path).name in modules
            merge(_definitions(path, text, module=module))
            handlers.extend(_js_string_handlers(path, text))

    issues: list[HandlerIssue] = []
    told: set[tuple[str, int]] = set()
    for handler in sorted(handlers, key=lambda h: (h.file, h.line)):
        found = definitions.get(handler.name, [])
        if not found or any(d.reachable for d in found):
            continue  # global (fine), or defined nowhere (the names check reports that)
        where = found[0]
        issues.append(HandlerIssue(handler.file, handler.line, (
            f'{handler.attribute}="{handler.name}(...)" on line {handler.line} calls {handler.name}, which is '
            f"defined {where.why} in {where.file} (line {where.line}), so the page can't reach it and nothing "
            f"happens; remove the {handler.attribute} attribute and {FIX}")))
        if (where.file, where.line) not in told:
            told.add((where.file, where.line))
            issues.append(HandlerIssue(where.file, where.line, (
                f"{handler.name} on line {where.line} is called by {handler.attribute}=\"{handler.name}(...)\" in "
                f"{handler.file} (line {handler.line}), but it is defined {where.why}, so that call does nothing; "
                f"attach it with addEventListener on the element instead (for example right after creating it)")))
    return issues
