"""Changes made by the AI on the person's own computer: small models cannot keep to the SEARCH/REPLACE format (seen
live with qwen2.5-coder:3b: 13 repeated whole-file blocks for a 56-line file, cut off at the output limit after 15
minutes), so a small file is asked for whole instead."""

from __future__ import annotations

import asyncio

import pytest

from app.services.llm.base_provider import CompletionResult
from app.services.llm.provider_manager import AIContext
from app.services.modification.patch_generator import (
    REWRITE_SYSTEM,
    WHOLE_FILE_MAX_LINES,
    PatchGenerationError,
    edit_file,
)

CURRENT = "const a = 1;\nconst b = 2;\nconsole.log(a + b);\n"
CHANGED = "const a = 1;\nconst b = 3;\nconsole.log(a + b);\n"


class Scripted:
    def __init__(self, *answers: tuple[str, str]) -> None:
        self.answers, self.requests = list(answers), []

    async def complete(self, request, ctx):  # noqa: ANN001, ANN201
        self.requests.append(request)
        text, finish = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return CompletionResult(provider="ollama", model="small", text=text, finish_reason=finish)


def run(ai: Scripted, ctx: AIContext | None, current: str = CURRENT):
    return asyncio.run(edit_file(ai, ctx, request="make b 3", plan_text="p", path="app.js", description="b is 3",
                                 current=current, related={"index.html": "<p>hi</p>\n"}, context_chars=10_000,
                                 max_output_tokens=4000, retries=0))


def test_the_local_ai_returns_a_small_file_whole() -> None:
    ai = Scripted(("```js\n" + CHANGED + "```", "stop"))
    result = run(ai, AIContext(local_only=True))
    assert result.content == CHANGED  # fences removed, and the change is shown to the person as a difference
    assert ai.requests[0].messages[0].content == REWRITE_SYSTEM
    assert "SEARCH" not in ai.requests[0].messages[1].content


def test_a_cut_off_or_partial_answer_is_asked_again_then_refused() -> None:
    ai = Scripted(("const a", "length"), (CHANGED, "stop"))
    assert run(ai, AIContext(local_only=True)).content == CHANGED
    assert "cut off" in ai.requests[1].messages[1].content
    long_file = "".join(f"const v{i} = {i};\n" for i in range(60))
    ai = Scripted(("const v0 = 0;\n", "stop"))  # most of the file missing: never proposed as the change
    with pytest.raises(PatchGenerationError):
        run(ai, AIContext(local_only=True), current=long_file)
    assert len(ai.requests) == 2


def test_online_ai_and_big_files_still_use_edit_blocks() -> None:
    block = "<<<<<<< SEARCH\nconst b = 2;\n=======\nconst b = 3;\n>>>>>>> REPLACE\n"
    ai = Scripted((block, "stop"))
    assert run(ai, None).content == CHANGED
    assert ai.requests[0].messages[0].content != REWRITE_SYSTEM
    big = CURRENT + "".join(f"// line {i}\n" for i in range(WHOLE_FILE_MAX_LINES))
    ai = Scripted((block, "stop"))
    assert "const b = 3;" in run(ai, AIContext(local_only=True), current=big).content
    assert ai.requests[0].messages[0].content != REWRITE_SYSTEM


# Seen with qwen2.5-coder:3b: asked for the whole file, it sometimes sends back only the function it changed.
HABITS = """document.addEventListener('DOMContentLoaded', () => {
    const list = document.getElementById('habit-list');
    let habits = JSON.parse(localStorage.getItem('habits')) || [];

    function renderHabits() {
        list.innerHTML = '';
        habits.forEach((habit) => {
            const li = document.createElement('li');
            li.textContent = habit.name;
            list.appendChild(li);
        });
    }

    function save() {
        localStorage.setItem('habits', JSON.stringify(habits));
    }

    renderHabits();
});
"""
ONLY_RENDER = """Here is the updated function:

```javascript
function renderHabits() {
    list.innerHTML = '';
    habits.forEach((habit, index) => {
        const li = document.createElement('li');
        li.textContent = habit.name;
        const remove = document.createElement('button');
        remove.textContent = 'Delete';
        remove.addEventListener('click', () => { habits.splice(index, 1); save(); renderHabits(); });
        li.appendChild(remove);
        list.appendChild(li);
    });
}
```

This adds a Delete button to each habit."""


def test_an_answer_with_only_the_changed_function_is_put_in_its_place() -> None:
    ai = Scripted((ONLY_RENDER, "stop"))
    result = run(ai, AIContext(local_only=True), current=HABITS)
    assert len(ai.requests) == 1  # no second request needed
    assert result.content.startswith("document.addEventListener('DOMContentLoaded', () => {\n")
    assert "        habits.forEach((habit, index) => {\n" in result.content  # indented like the function it replaced
    assert "remove.textContent = 'Delete';" in result.content and "Here is" not in result.content
    assert "function save()" in result.content and result.content.endswith("    renderHabits();\n});\n")
    assert result.content.count("function renderHabits()") == 1


def test_explanations_around_a_whole_file_are_left_out() -> None:
    ai = Scripted(("Sure! Here is the file:\n```js\n" + CHANGED + "```\nI changed b to 3.", "stop"))
    assert run(ai, AIContext(local_only=True)).content == CHANGED


def test_the_lines_that_mark_the_file_in_the_request_are_left_out() -> None:
    """Seen live: qwen2.5-coder:3b returned the file between our own "===== app.js =====" lines."""
    for answer in ("===== app.js =====\n" + CHANGED + "===== end of app.js =====\n",
                   "```js\n===== app.js =====\n" + CHANGED + "===== end of app.js =====\n```",
                   "===== app.js =====\n```js\n" + CHANGED + "```\n===== end of app.js ====="):
        assert run(Scripted((answer, "stop")), AIContext(local_only=True)).content == CHANGED, answer


def test_a_partial_answer_is_only_put_in_place_when_it_is_clearly_safe() -> None:
    from app.services.modification.snippet_merge import merge_snippet

    assert merge_snippet("app.js", HABITS, "function unknownName() {}\n") is None  # matches nothing in the file
    assert merge_snippet("app.js", HABITS, "renderHabits();\n") is None  # not a whole function
    assert merge_snippet("app.js", HABITS, "function save() {\n") is None  # broken
    twice = HABITS + "function save() {}\n"
    assert merge_snippet("app.js", twice, "function save() { return 1; }\n") is None  # which one? refuse
    added = merge_snippet("app.js", HABITS, "function save() {\n    store();\n}\nfunction store() {}\n")
    assert added is not None and "\n    function store() {}\n" in added  # a new function goes next to the changed one
    py = "import os\n\n\ndef a():\n    return 1\n\n\nclass B:\n    def c(self):\n        return 2\n"
    merged = merge_snippet("m.py", py, "def c(self):\n    return 3\n")
    assert merged == py.replace("return 2", "return 3")
    assert merge_snippet("m.py", py, "x = 1\ndef a():\n    return 5\n") is None


def test_the_ai_is_shown_the_code_around_a_reported_line() -> None:
    from app.services.modification.change_validator import problems_by_file

    report = {"errors": [{"file": "app.js", "check": "syntax",
                          "message": "The change introduces a syntax error: line 5: unexpected syntax"}]}
    text = "".join(f"line{i}\n" for i in range(1, 11))
    [problem] = problems_by_file(report, {"app.js": text})["app.js"]
    assert ">>    5 | line5" in problem and "      2 | line2" in problem and "      7 | line7" in problem
    assert "line8" not in problem and "line1\n" not in problem
    assert problems_by_file(report)["app.js"] == ["[syntax] The change introduces a syntax error: line 5: unexpected syntax"]
