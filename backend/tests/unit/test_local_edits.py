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
