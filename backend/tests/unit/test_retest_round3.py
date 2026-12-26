"""Third retest: one time limit per change request, real provider errors and pausing failing services, too-big
plans narrowed instead of failing, plain change summaries."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import AIUnavailableError
from app.models.user import User
from app.schemas.modification import ModificationPlan, PlannedChange
from app.services.llm.base_provider import BaseProvider, ChatMessage, CompletionRequest, hide_account_ids
from app.services.llm.provider_manager import end_job_deadline, job_time_left, start_job_deadline
from app.services.llm.provider_manager import StructuredResult
from app.services.jobs.runner import JobCancelled
from app.services.llm.usage_tracker import UsageTracker, plain_reason
from app.services.modification.change_planner import (
    PlanTooBig,
    finalize_plan,
    looks_technical,
    narrow_plan,
    plain_summary,
)
from tests.conftest import register_and_login
from tests.fakes import error_response
from tests.unit.test_modification_flow import PAGINATION_PLAN, STORE, Env, env  # noqa: F401 - env is a fixture

REQ = CompletionRequest(messages=[ChatMessage(role="user", content="say hi")], max_output_tokens=32)


# ------------------------------------------------------------------ 1. one time limit for the whole request

@pytest.mark.anyio
async def test_a_call_still_running_is_stopped_at_the_time_limit(manager, db):
    async def hangs(request, model):  # noqa: ANN001, ANN202
        await asyncio.sleep(30)

    manager.providers["gemini"].complete = hangs
    token = start_job_deadline(0.3)
    began = time.monotonic()
    try:
        with pytest.raises(AIUnavailableError) as info:
            await manager.complete(REQ)
    finally:
        end_job_deadline(token)
    assert time.monotonic() - began < 3  # not the 30 seconds the call would have taken
    assert info.value.details["reason"] == "time_limit"
    assert "limit, so it was stopped" in info.value.message
    assert info.value.details["attempts"][-1]["message"] == "stopped: the time limit was reached"


@pytest.mark.anyio
async def test_no_ai_call_starts_once_the_time_is_used_up(manager, fake_ai):
    token = start_job_deadline(0.01)
    try:
        await asyncio.sleep(0.05)
        with pytest.raises(AIUnavailableError) as info:
            await manager.complete(REQ)
    finally:
        end_job_deadline(token)
    assert info.value.details["reason"] == "time_limit"
    assert not any(fake_ai.completion_requests(p) for p in ("gemini", "groq", "openrouter", "ollama"))


@pytest.mark.anyio
async def test_the_limit_belongs_to_one_job_only(manager):
    assert job_time_left() is None  # nothing set: other work has no such limit
    token = start_job_deadline(240)
    assert 239 < job_time_left() <= 240
    end_job_deadline(token)
    assert job_time_left() is None
    assert (await manager.complete(REQ)).provider == "gemini"


def test_a_slow_change_request_stops_at_the_limit_and_changes_nothing(env: Env) -> None:
    env.app.state.settings.ai_job_deadline_seconds = 1.5
    answer = env.fake_ai.responder

    def slow(provider: str, body: dict) -> str:
        time.sleep(2)  # the plan arrives after the limit, so no further AI call may start
        return answer(provider, body)

    env.fake_ai.responder = slow
    mod, job = env.propose()
    assert job["status"] == "failed" and mod["approval_status"] == "failed"
    assert "1.5-second limit, so it was stopped" in job["error"]
    assert "Nothing in your project was changed" in job["error"]
    assert [c[0] for c in env.script.calls] in ([], ["plan"])  # no file was edited after the limit
    assert env.read("app/store.py") == STORE


def test_time_in_the_queue_is_not_counted(env: Env) -> None:
    env.app.state.settings.ai_job_deadline_seconds = 240
    seen = []
    service = env.app.state.modification
    real = service._run

    async def spy(modification_id, job):  # noqa: ANN001, ANN202
        seen.append(job_time_left())
        return await real(modification_id, job)

    service._run = spy
    _, job = env.propose()
    assert job["status"] == "succeeded", job
    assert 235 < seen[0] <= 240  # the clock starts when the job itself starts


def test_a_change_with_only_local_ai_gets_the_longer_limit(env: Env) -> None:
    env.app.state.settings.ai_job_deadline_seconds = 240
    env.app.state.settings.ai_local_job_deadline_seconds = 1800
    service = env.app.state.modification
    seen = []
    real = service._run

    async def spy(modification_id, job):  # noqa: ANN001, ANN202
        seen.append((service._local_only(modification_id), job_time_left()))
        raise JobCancelled()  # only the limit matters here

    service._run = spy
    env.modify(local_only=True)
    env.modify()
    service._run = real
    for _ in range(100):
        if len(seen) == 2:
            break
        time.sleep(0.05)
    local, online = sorted(seen, key=lambda s: -s[1])
    assert local[0] is True and 1795 < local[1] <= 1800  # a laptop needs minutes per answer
    assert online[0] is False and 235 < online[1] <= 240


# ------------------------------------------------------------------ 2. real errors, and skipping failing services

def test_openrouter_shows_the_real_reason_without_ids() -> None:
    body = json.dumps({"error": {"message": "Provider returned error", "code": 404, "metadata": {
        "raw": json.dumps({"status": 404,
                           "detail": "Function 'f1': Not found for account 'sxpm0VR-knE2_K2__i14ZbzmXEludX'"}),
        "provider_name": "Nvidia"}}})
    text = hide_account_ids(BaseProvider._extract_error_message(body))
    assert text == "Provider returned error: Nvidia: Function 'f1': Not found for account [id hidden]"
    raw_text = json.dumps({"error": {"message": "Provider returned error", "code": 429, "metadata": {
        "raw": "google/gemma is temporarily rate-limited upstream", "provider_name": "Google AI Studio"}}})
    assert BaseProvider._extract_error_message(raw_text).endswith("Google AI Studio: google/gemma is temporarily "
                                                                 "rate-limited upstream")
    groq = "Request too large for model `x` in organization `org_01m4x42hy3e1nv1mwzb6921z1w` service tier"
    assert "org_01" not in hide_account_ids(groq) and "Request too large" in hide_account_ids(groq)


@pytest.mark.anyio
async def test_a_service_failing_again_and_again_is_skipped(manager, fake_ai, settings):
    fake_ai.queue("gemini", *[error_response(500, "internal error")] * 4)
    assert (await manager.complete(REQ)).provider == "groq"
    assert manager.cooldown_remaining("gemini") == pytest.approx(settings.ai_provider_pause_seconds, abs=5)
    assert "failed 4 times in a row" in manager._cooldown_reason["gemini"]
    before = len(fake_ai.completion_requests("gemini"))
    assert (await manager.complete(REQ)).provider == "groq"
    assert len(fake_ai.completion_requests("gemini")) == before  # skipped, not asked again


@pytest.mark.anyio
async def test_a_success_resets_the_count(manager, fake_ai):
    fake_ai.queue("gemini", *[error_response(500, "internal error")] * 3)
    assert (await manager.complete(REQ)).provider == "gemini"  # its next model answered
    assert manager.cooldown_remaining("gemini") == 0 and "gemini" not in manager._failures_in_a_row


@pytest.mark.anyio
async def test_too_big_is_not_the_service_failing(manager, fake_ai):
    fake_ai.queue("gemini", *[error_response(400, "Request too large for model: reduce the length")] * 5)
    await manager.complete(REQ)
    assert manager.cooldown_remaining("gemini") == 0 and manager._failures_in_a_row.get("gemini", 0) == 0


@pytest.mark.anyio
async def test_a_refused_key_pauses_the_service_at_once(manager, fake_ai, settings):
    fake_ai.queue("gemini", error_response(401, "API key not valid"))
    assert (await manager.complete(REQ)).provider == "groq"
    assert manager.cooldown_remaining("gemini") == pytest.approx(settings.ai_quota_cooldown_seconds, abs=5)
    fake_ai.queue("groq", error_response(403, "model not allowed"))  # one model refused: not a pause by itself
    await manager.complete(REQ)
    assert manager.cooldown_remaining("groq") == 0


def test_plain_reasons() -> None:
    assert plain_reason("quota_exhausted", "You exceeded your current quota").startswith("Its free requests")
    assert plain_reason("bad_request", "Request too large for model x").startswith("The request was too big")
    assert plain_reason("rate_limited", "Rate limit reached on tokens per minute (TPM)").startswith("Too many requests")
    assert plain_reason("timeout", "stopped: the time limit was reached").startswith("Stopped because")
    assert plain_reason("model_not_found", "Not found for account").startswith("It lists a model")
    assert plain_reason("weird", "?") == "Another error."


def test_usage_page_lists_why_requests_failed(client: TestClient) -> None:
    headers = register_and_login(client)
    db = client.app.state.db
    with db.session() as session:
        uid = session.query(User).one().id
    usage = UsageTracker(db)
    for _ in range(3):
        usage.record(provider="gemini", model="g1", status="rate_limited", user_id=uid, error_kind="quota_exhausted",
                     error_message="HTTP 429: You exceeded your current quota")
    usage.record(provider="gemini", model="g2", status="error", user_id=uid, error_kind="server",
                 error_message="HTTP 503: high demand")
    usage.record(provider="groq", model="q", status="error", user_id=uid, error_kind="bad_request",
                 error_message="Request too large in organization `org_01m4x42hy3e1nv1mwzb6921z1w`")
    usage.record(provider="groq", model="q", status="success", user_id=uid)
    out = client.get("/api/users/usage", headers=headers).json()
    by = {p["provider"]: p for p in out["by_provider"]}
    gemini = by["gemini"]["problems"]
    assert [p["count"] for p in gemini] == [3, 1]
    assert gemini[0]["reason"].startswith("Its free requests") and gemini[1]["reason"].startswith("It was overloaded")
    assert by["groq"]["problems"][0]["reason"].startswith("The request was too big")
    assert "exceeded your current quota" not in str(out) and "org_01" not in str(out)  # the services' own (technical) words are not shown


# ------------------------------------------------------------------ 3. too-big plans are narrowed, not refused

def _plan(paths: list[str]) -> ModificationPlan:
    return ModificationPlan(is_code_change_request=True, summary="s",
                            changes=[PlannedChange(path=p, action="create", description="d") for p in paths])


def test_finalize_says_too_big_or_keeps_the_first_files() -> None:
    plan = _plan([f"f{i}.py" for i in range(5)])
    with pytest.raises(PlanTooBig) as info:
        finalize_plan(plan, existing={}, max_files=3, max_file_bytes=1000)
    assert (info.value.count, info.value.limit) == (5, 3)
    final = finalize_plan(plan, existing={}, max_files=3, max_file_bytes=1000, trim=True)
    assert [c.path for c in final.changes] == ["f0.py", "f1.py", "f2.py"]
    assert "f3.py, f4.py can be changed in a next step" in final.warnings[-1]


class OneAnswer:
    """A stand-in for the AI that gives one fixed answer."""

    def __init__(self, data=None, text: str = "", fail: bool = False):  # noqa: ANN001
        self.data, self.text, self.fail, self.requests = data, text, fail, []

    async def complete_json(self, request, schema, ctx):  # noqa: ANN001, ANN201
        self.requests.append(request)
        return StructuredResult(data=self.data, result=None, attempts=1)

    async def complete(self, request, ctx):  # noqa: ANN001, ANN201
        self.requests.append(request)
        if self.fail:
            raise AIUnavailableError("All AI providers failed for this request")
        return type("R", (), {"text": self.text})()


@pytest.mark.anyio
async def test_narrowing_keeps_only_files_from_the_first_plan() -> None:
    first = _plan(["a.py", "b.py", "c.py"])
    ai = OneAnswer(_plan(["c.py", "new.py", "a.py"]))
    out = await narrow_plan(ai, None, prompt="make it look better", plan=first, limit=2)
    assert [c.path for c in out.data.changes] == ["c.py", "a.py"]  # "new.py" was not in the plan
    asked = ai.requests[0].messages[1].content
    assert "changes 3 files, but at most 2 files" in asked and "make it look better" in asked
    nothing = await narrow_plan(OneAnswer(_plan(["zzz.py"])), None, prompt="p", plan=first, limit=2)
    assert [c.path for c in nothing.data.changes] == ["a.py", "b.py", "c.py"]  # cut to the limit afterwards


def test_a_too_big_plan_is_narrowed_and_the_change_goes_ahead(env: Env) -> None:
    env.app.state.settings.modification_max_files = 2
    narrowed = dict(PAGINATION_PLAN, summary="Lists show 10 items at a time.", changes=PAGINATION_PLAN["changes"][:2])
    env.script.plans = [PAGINATION_PLAN, narrowed]
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert {f["path"] for f in mod["files"]} == {"app/store.py", "app/main.py"}
    plans = [b for b in env.script.bodies if "changing an EXISTING codebase" in b]
    assert "Change at most 2 files" in plans[0] and "but at most 2 files can be changed in one step" in plans[1]
    assert any("narrowed to the 2 that matter most" in w for w in mod["warnings"])


def test_a_plan_still_too_big_after_narrowing_keeps_its_first_files(env: Env) -> None:
    env.app.state.settings.modification_max_files = 2
    env.script.plans = [PAGINATION_PLAN, PAGINATION_PLAN]
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert {f["path"] for f in mod["files"]} == {"app/store.py", "app/main.py"}
    assert any("app/pagination.py can be changed in a next step" in w for w in mod["warnings"])


# ------------------------------------------------------------------ 8. plain change summaries

def test_technical_summaries_are_recognised() -> None:
    assert looks_technical("Wraps the list in memo and fixes the useEffect dependency array.")
    assert looks_technical("Updates App.jsx to add a toggle.")
    assert looks_technical("Adds paging to list_items() on the server.")
    assert not looks_technical("The page gets a cleaner layout, bigger buttons and a dark header.")


@pytest.mark.anyio
async def test_plain_summary_rewrites_or_keeps_the_original() -> None:
    tech = "Wraps the list in memo and fixes the useEffect dependency array."
    assert await plain_summary(OneAnswer(text=' "The list no longer flickers." '), None, prompt="p",
                               summary=tech) == "The list no longer flickers."
    assert await plain_summary(OneAnswer(fail=True), None, prompt="p", summary=tech) == tech  # AI down: keep it
    assert await plain_summary(OneAnswer(text="Uses useMemo now."), None, prompt="p", summary=tech) == tech


def test_the_change_summary_is_in_plain_words(env: Env) -> None:
    env.script.plan = dict(PAGINATION_PLAN, summary="Adds limit/offset params to list_items() and the items() route.")
    answer = env.fake_ai.responder

    def with_rewrite(provider: str, body: dict) -> str:
        if "for someone who does not program. Say in one or two" in json.dumps(body):
            return "The items list now shows 10 items at a time, with a way to see the next ones."
        return answer(provider, body)

    env.fake_ai.responder = with_rewrite
    mod, job = env.propose()
    assert job["status"] == "succeeded", job
    assert mod["summary"] == "The items list now shows 10 items at a time, with a way to see the next ones."
    plan_request = [b for b in env.script.bodies if "changing an EXISTING codebase" in b][0]
    assert "Write \\\"summary\\\" for someone who does not program" in plan_request


def test_out_of_time_during_corrections_keeps_the_change(env: Env) -> None:
    from app.services.llm.provider_manager import _job_deadline
    from tests.unit.test_modification_flow import block

    broken = block("def list_items():\n    return ITEMS", "def list_items(:\n    return ITEMS")
    env.script.edits["app/store.py"] = [broken]
    answer = env.fake_ai.responder

    def time_runs_out(provider: str, body: dict) -> str:
        text = answer(provider, body)
        if "You write ONE new file" in json.dumps(body):  # the last file: the job's time is used up after it
            _job_deadline.set((time.monotonic() - 1, 240))
        return text

    env.fake_ai.responder = time_runs_out
    mod, job = env.propose()
    assert job["status"] == "succeeded", job  # the proposal is kept for review, with what is still wrong
    assert mod["validation"]["passed"] is False and mod["correction_attempts"] == 0
    assert "The time limit was reached before every problem could be corrected" in mod["warnings"]
    assert "fix" not in [c[0] for c in env.script.calls]
