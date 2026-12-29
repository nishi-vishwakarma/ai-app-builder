"""Inline handlers (onclick="name(...)") that call a function defined inside another function: the click does
nothing. Seen in apps built by qwen2.5-coder:3b, which wraps its whole script in a DOMContentLoaded callback."""

from __future__ import annotations

from pathlib import Path

from app.services.code_analysis.code_indexer import build_index
from app.services.generation.inline_handlers import check_inline_handlers
from app.services.modification.change_validator import validate_changes

HTML = """<!DOCTYPE html>
<html><body>
<form id="f"><input id="name"><button type="button" onclick="addHabit()">Add</button></form>
<button onclick="clearAll()">Clear</button>
<button onclick="alert('hi')">Hi</button>
<ul id="habit-list"></ul>
<script>
function clearAll() { localStorage.clear(); }
</script>
<script src="app.js" defer></script>
</body></html>
"""
JS = """document.addEventListener('DOMContentLoaded', () => {
    const list = document.getElementById('habit-list');
    let habits = [];
    function addHabit() { habits.push(1); render(); }
    function deleteHabit(i) { habits.splice(i, 1); render(); }
    window.toggleHabit = (i) => {};
    function render() {
        list.innerHTML = habits.map((h, i) => `<li>${h}
          <button onclick="deleteHabit(${i})">Delete</button>
          <input type="checkbox" onchange="toggleHabit(${i})"></li>`).join('');
    }
});
"""
FIXED_JS = """document.addEventListener('DOMContentLoaded', () => {
    const list = document.getElementById('habit-list');
    let habits = [];
    function addHabit() { habits.push(1); render(); }
    document.getElementById('add').addEventListener('click', addHabit);
    function render() { list.textContent = habits.length; }
});
"""


def test_handlers_the_page_cannot_reach_are_found_with_both_lines() -> None:
    found = [(i.file, i.line, i.message) for i in check_inline_handlers({"index.html": HTML, "app.js": JS})]
    assert [(f, line) for f, line, _ in found] == [("app.js", 9), ("app.js", 5), ("index.html", 3), ("app.js", 4)]
    handler = found[2][2]
    assert handler.startswith('onclick="addHabit(...)" on line 3 calls addHabit, which is defined inside another '
                              "function in app.js (line 4)")
    assert "addEventListener" in handler and "remove the onclick attribute" in handler
    assert "attach it with addEventListener" in found[3][2]
    # Fine: a function of an inline script (global), a browser built-in, and one put on window on purpose.
    assert not any(name in m for _, _, m in found for name in ("clearAll", "alert", "toggleHabit"))


def test_a_module_script_is_not_reachable_either() -> None:
    page = '<button onclick="go()">Go</button>\n<script type="module" src="main.js"></script>\n'
    issues = check_inline_handlers({"index.html": page, "main.js": "function go() {}\n"})
    assert [(i.file, i.line) for i in issues] == [("index.html", 1), ("main.js", 1)]
    assert "in a module script" in issues[0].message
    assert check_inline_handlers({"index.html": page.replace(' type="module"', ""), "main.js": "function go() {}\n"}) == []


def test_the_build_check_reports_them(tmp_path: Path) -> None:
    from app.services.generation.project_validator import validate_project

    (tmp_path / "index.html").write_text(HTML, encoding="utf-8")
    (tmp_path / "app.js").write_text(JS, encoding="utf-8")
    report = validate_project(tmp_path)
    found = [(i.file, i.line) for i in report.errors if "addEventListener" in i.message]
    assert sorted(found) == [("app.js", 4), ("app.js", 5), ("app.js", 9), ("index.html", 3)]


def test_a_change_reports_them_also_when_it_copies_an_old_one(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(HTML, encoding="utf-8")
    (tmp_path / "app.js").write_text(FIXED_JS, encoding="utf-8")
    index = build_index(tmp_path, max_files=100, max_parse_bytes=100_000)
    # The change writes index.html, which already had onclick="addHabit()": the change keeps a broken button.
    copied = HTML.replace("<ul", "<p>Habits</p>\n<ul")
    report = validate_changes(index, {"index.html": HTML}, {"index.html": copied})
    assert not report["passed"]
    assert [(e["file"], e["check"]) for e in report["errors"]] == [("index.html", "pages")]
    assert "onclick=\"addHabit(...)\" on line 3" in report["errors"][0]["message"]
    # A change that doesn't write the files with the problem is not blamed for it.
    report = validate_changes(index, {"README.md": None}, {"README.md": "# Habits\n"})
    assert report["passed"]


def test_every_prompt_that_writes_code_says_so() -> None:
    from app.services.generation.app_shape import SIMPLE_PAGE_SHAPE
    from app.services.generation.code_generator import SYSTEM
    from app.services.modification.patch_generator import CREATE_SYSTEM, EDIT_SYSTEM, REWRITE_SYSTEM

    for prompt in (SYSTEM, SIMPLE_PAGE_SHAPE, EDIT_SYSTEM, REWRITE_SYSTEM, CREATE_SYSTEM):
        assert "use addEventListener, never inline onclick" in prompt.replace("Use addEventListener", "use addEventListener")
