"""Put a partial answer back into its file.

Asked for a whole updated file, small models (the AI on a person's own computer) often return only the function they
changed. ``merge_snippet`` puts each function of such an answer in place of the one with the same name in the file
(a new function goes after the last one replaced). It refuses (returns None) whenever that is not clearly safe: the
answer holds anything other than whole functions or classes, a name matches no or several places, or the result has a
syntax error the file did not have. The person still sees only the difference before anything is applied.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import PurePosixPath

from app.services.code_analysis import tree_sitter_support as tsx


@dataclass
class _Item:
    name: str
    first: int  # 0-based line numbers, both inclusive
    last: int


def merge_snippet(path: str, current: str, snippet: str) -> str | None:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".py":
        found = _python_items(snippet, top_only=True), _python_items(current, top_only=False)
    elif tsx.grammar_for(path):
        found = _js_items(path, snippet, top_only=True), _js_items(path, current, top_only=False)
    else:
        return None
    pieces, targets = found
    if not pieces or targets is None:
        return None
    lines, new_lines = current.split("\n"), snippet.split("\n")
    replace: dict[int, tuple[int, list[str]]] = {}  # first line in the file -> (last line, new lines)
    additions: list[list[str]] = []
    for piece in pieces:
        text = new_lines[piece.first:piece.last + 1]
        matches = [t for t in targets if t.name == piece.name]
        if len(matches) > 1:
            return None
        if not matches:
            additions.append(text)
            continue
        target = matches[0]
        if target.first < 0 or target.first in replace:
            return None
        replace[target.first] = (target.last, _reindent(text, _indent(lines[target.first])))
    if not replace:
        return None  # nothing in the answer belongs to this file: it is not part of it
    if any(a.first <= b.first <= a.last for a in targets for b in targets if a is not b and
           a.first in replace and b.first in replace):
        return None  # one replaced function inside another
    out: list[str] = []
    last_replaced = max(replace)
    i = 0
    while i < len(lines):
        if i in replace:
            end, text = replace[i]
            out.extend(text)
            if i == last_replaced:
                for extra in additions:
                    out.extend([""] + _reindent(extra, _indent(lines[i])))
            i = end + 1
        else:
            out.append(lines[i])
            i += 1
    merged = "\n".join(out)
    if _broken(path, merged) and not _broken(path, current):
        return None
    return merged


def _indent(line: str) -> str:
    return line[:len(line) - len(line.lstrip())]


def _reindent(text: list[str], indent: str) -> list[str]:
    base = min((len(_indent(t)) for t in text if t.strip()), default=0)
    return [indent + t[base:] if t.strip() else "" for t in text]


def _broken(path: str, text: str) -> bool:
    if path.endswith(".py"):
        try:
            ast.parse(text)
        except SyntaxError:
            return True
        return False
    tree = tsx.parse(path, text.encode("utf-8"))
    return tree is None or tree.root_node.has_error


def _python_items(text: str, *, top_only: bool) -> list[_Item] | None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    kinds = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    if top_only and any(not isinstance(n, kinds) for n in tree.body):
        return None  # more than functions and classes: not something to put into place
    nodes = tree.body if top_only else [n for n in ast.walk(tree) if isinstance(n, kinds)]
    return [_Item(n.name, min([n.lineno] + [d.lineno for d in n.decorator_list]) - 1, n.end_lineno - 1)
            for n in nodes if isinstance(n, kinds)]


_JS_FUNCTION_VALUES = ("arrow_function", "function_expression", "function")


def _js_name(node) -> str | None:  # noqa: ANN001
    """The name of a function or class statement, or None for anything else."""
    if node.type == "export_statement":
        inner = node.child_by_field_name("declaration")
        return _js_name(inner) if inner is not None else None
    if node.type in ("function_declaration", "generator_function_declaration", "class_declaration"):
        name = node.child_by_field_name("name")
        return name.text.decode("utf-8") if name is not None else None
    if node.type in ("lexical_declaration", "variable_declaration"):
        declarators = [c for c in node.named_children if c.type == "variable_declarator"]
        if len(declarators) == 1:
            value = declarators[0].child_by_field_name("value")
            name = declarators[0].child_by_field_name("name")
            if value is not None and value.type in _JS_FUNCTION_VALUES and name is not None and name.type == "identifier":
                return name.text.decode("utf-8")
    return None


def _js_items(path: str, text: str, *, top_only: bool) -> list[_Item] | None:
    tree = tsx.parse(path, text.encode("utf-8"))
    if tree is None or tree.root_node.has_error:
        return None
    lines = text.split("\n")
    items: list[_Item] = []
    if top_only:
        for node in tree.root_node.named_children:
            if node.type == "comment":
                continue
            name = _js_name(node)
            if name is None:
                return None
            items.append(_Item(name, node.start_point[0], node.end_point[0]))
        return items
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        name = _js_name(node) if node.parent is None or node.parent.type != "export_statement" else None
        if name is None:
            continue
        first, last = node.start_point[0], node.end_point[0]
        # Only a statement on lines of its own can be swapped line by line.
        if lines[first][:node.start_point[1]].strip() or lines[last][node.end_point[1]:].strip(" \t;"):
            items.append(_Item(name, -1, -1))  # still counts, so a name in two places is refused
            continue
        items.append(_Item(name, first, last))
    return items
