"""Mistakes that parse but stop a page when it runs, seen in a Habit Checklist built by qwen2.5-coder:3b: the check
said "Passed", yet no habit ever showed (``classList.add('')`` throws) and Delete could not work (``const habits``
was reassigned)."""

from __future__ import annotations

from pathlib import Path

from app.services.code_analysis.code_indexer import build_index
from app.services.generation.code_checks import check_code
from app.services.generation.code_generator import joined_ok
from app.services.modification.change_validator import validate_changes

APP = """document.addEventListener('DOMContentLoaded', () => {
    const list = document.getElementById('habit-list');
    const habits = JSON.parse(localStorage.getItem('habits')) || [];
    let shown = 0;

    function renderHabits() {
        list.innerHTML = '';
        habits.forEach((habit, index) => {
            const li = document.createElement('li');
            li.classList.add(habit.done ? 'done' : '');
            li.textContent = habit.name;
            list.appendChild(li);
            shown++;
        });
    }

    function deleteHabit(index) {
        habits = habits.filter((h, i) => i !== index);
        renderHabits();
    }

    renderHabits();
});
"""


def test_the_mistakes_that_stopped_the_habit_app_are_found() -> None:
    check = check_code("app.js", APP)
    assert check.mistakes == [
        "classList.add() on line 10 gets an empty class name, which stops the script; only call it when there is "
        "a class to add (for example classList.toggle('done', isDone))",
        "'habits' is changed on line 18, but it is declared with const (line 3), which stops the script; "
        "declare it with let",
    ]
    assert check.problems == []  # not damage from joining parts of a file: such a file is not written again
    assert joined_ok("app.js", APP)


def test_code_that_works_is_left_alone() -> None:
    fine = """let habits = [];
const list = document.getElementById('l');
function add(name, i) {
    habits = habits.concat([name]);
    i = i + 1;
    for (const h of habits) { list.classList.toggle('done', h.done); list.classList.contains(''); }
    list.classList.add(h ? 'done' : 'open');
}
function other() { const count = 1; return count; }
function again() { let count = 0; count += 1; return count; }
"""
    assert check_code("app.js", fine).mistakes == []


def test_the_build_check_and_the_change_check_report_them(tmp_path: Path) -> None:
    from app.services.generation.project_validator import validate_project

    (tmp_path / "index.html").write_text('<ul id="habit-list"></ul><script src="app.js"></script>\n', encoding="utf-8")
    (tmp_path / "app.js").write_text(APP, encoding="utf-8")
    report = validate_project(tmp_path)
    names = [i for i in report.issues if i.check == "names"]
    assert report.status == "failed" and len(names) == 2 and {i.line for i in names} == {10, 18}

    fixed = APP.replace("const habits", "let habits").replace("habit.done ? 'done' : ''", "'habit'")
    (tmp_path / "app.js").write_text(fixed, encoding="utf-8")
    index = build_index(tmp_path, max_files=100, max_parse_bytes=100_000)
    broken_again = fixed.replace("let habits", "const habits")
    report = validate_changes(index, {"app.js": fixed}, {"app.js": broken_again})
    assert not report["passed"]
    assert "The change makes the code stop when it runs: 'habits' is changed on line 18" in report["errors"][0]["message"]
    # Already there before the change: worth knowing, but it does not block the change.
    report = validate_changes(index, {"app.js": broken_again}, {"app.js": broken_again + "// more\n"})
    assert report["passed"] and any("Already in the code before" in w["message"] for w in report["warnings"])
