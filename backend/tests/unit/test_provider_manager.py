"""Provider manager orchestration (MOCKED providers via fake HTTP)."""

from __future__ import annotations


import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select

from app.core.exceptions import AIResponseError, AIUnavailableError, ModelNotAvailableError
from app.models.usage import UsageRecord
from app.services.llm.base_provider import ChatMessage, CompletionRequest
from app.services.llm.model_registry import rank_key
from app.services.llm.provider_manager import AIContext
from tests.conftest import build_manager, make_settings
from tests.fakes import error_response

pytestmark = pytest.mark.anyio

REQ = CompletionRequest(messages=[ChatMessage(role="user", content="say hi")], max_output_tokens=32)


def usage_rows(db):
    with db.session() as s:
        return s.scalars(select(UsageRecord).order_by(UsageRecord.id)).all()


async def test_uses_priority_order_and_records_usage(manager, fake_ai, db):
    result = await manager.complete(REQ, AIContext(purpose="unit"))
    assert result.provider == "gemini"
    assert result.model == "gemini-2.5-flash"  # ranked default: stable flash over flash-lite
    rows = usage_rows(db)
    assert [(r.provider, r.status, r.input_tokens, r.output_tokens, r.purpose) for r in rows] == [
        ("gemini", "success", 12, 5, "unit")
    ]


async def test_configurable_priority(tmp_path, db, fake_ai):
    settings = make_settings(tmp_path, ai_provider_priority="groq,gemini")
    manager = build_manager(settings, db, fake_ai)
    assert (await manager.complete(REQ)).provider == "groq"
    assert manager.priority == ["groq", "gemini"]


async def test_preferred_provider_and_model(manager):
    result = await manager.complete(REQ, AIContext(provider="groq", model="llama-3.1-8b-instant"))
    assert (result.provider, result.model) == ("groq", "llama-3.1-8b-instant")


async def test_retries_transient_errors_with_backoff(manager, fake_ai, db):
    fake_ai.queue("gemini", error_response(500, "boom"), httpx.ConnectError("reset"))
    result = await manager.complete(REQ)
    assert (result.provider, result.model) == ("gemini", "gemini-2.5-flash")  # same model, retried
    assert len(fake_ai.completion_requests("gemini")) == 3
    assert len(manager._sleep.calls) == 2
    assert [r.status for r in usage_rows(db)] == ["error", "error", "success"]


async def test_retries_are_bounded_then_falls_back(manager, fake_ai, settings):
    fake_ai.queue("gemini", *[error_response(500, "down")] * 20)
    result = await manager.complete(REQ)
    assert result.provider == "groq"
    # 2 free gemini models in the fake, each tried (1 + max_retries) times, never more; and a service that failed
    # ai_provider_failures_in_a_row_before_pause times in a row is skipped before that
    assert len(fake_ai.completion_requests("gemini")) == min(2 * (settings.ai_max_retries + 1),
                                                             settings.ai_provider_failures_in_a_row_before_pause)
    assert "in a row" in manager._cooldown_reason["gemini"]


async def test_overloaded_model_switches_to_next_model_without_waiting(manager, fake_ai, db):
    fake_ai.queue("gemini", error_response(503, "This model is currently experiencing high demand."))
    result = await manager.complete(REQ)
    assert (result.provider, result.model) == ("gemini", "gemini-2.0-flash-lite")
    assert manager._sleep.calls == []
    assert [(r.model, r.status) for r in usage_rows(db)] == [
        ("gemini-2.5-flash", "error"), ("gemini-2.0-flash-lite", "success")]


async def test_overloaded_model_is_skipped_by_following_requests(manager, fake_ai, settings):
    fake_ai.queue("gemini", error_response(503, "high demand"))
    await manager.complete(REQ)
    assert 0 < manager.cooldown_remaining("gemini", "gemini-2.5-flash") <= settings.ai_overload_cooldown_seconds
    assert manager.cooldown_remaining("gemini") == 0  # only that model, not the provider
    await manager.complete(REQ)
    models = [r.url.path for r in fake_ai.completion_requests("gemini")]
    assert sum("gemini-2.5-flash:" in m for m in models) == 1  # not asked again
    assert sum("gemini-2.0-flash-lite:" in m for m in models) == 2


async def test_timeout_switches_model(manager, fake_ai):
    fake_ai.queue("gemini", httpx.ReadTimeout("slow"))
    result = await manager.complete(REQ)
    assert result.model == "gemini-2.0-flash-lite"
    assert len(fake_ai.completion_requests("gemini")) == 2


async def test_pinned_model_is_never_swapped(manager, fake_ai):
    fake_ai.queue("gemini", error_response(503, "high demand"))
    result = await manager.complete(REQ, AIContext(provider="gemini", model="gemini-2.5-flash"))
    assert result.provider == "groq"  # fell back across providers, not to another gemini model
    assert len(fake_ai.completion_requests("gemini")) == 1


async def test_models_per_provider_limit(tmp_path, db, fake_ai):
    manager = build_manager(make_settings(tmp_path, ai_max_models_per_provider=1), db, fake_ai)
    fake_ai.queue("gemini", error_response(503, "high demand"))
    assert (await manager.complete(REQ)).provider == "groq"
    assert len(fake_ai.completion_requests("gemini")) == 1


async def test_rate_limit_short_retry_after_is_honoured(manager, fake_ai):
    fake_ai.queue("gemini", error_response(429, "slow down", headers={"retry-after": "2"}))
    result = await manager.complete(REQ)
    assert result.provider == "gemini"
    assert manager._sleep.calls == [2.0]


async def test_rate_limit_long_retry_after_cools_down_that_model_only(manager, fake_ai):
    fake_ai.queue("gemini", error_response(429, "slow down", headers={"retry-after": "120"}))
    result = await manager.complete(REQ)
    assert (result.provider, result.model) == ("gemini", "gemini-2.0-flash-lite")
    assert manager._sleep.calls == []  # never waited 120s
    assert manager.cooldown_remaining("gemini", "gemini-2.5-flash") > 100
    assert manager.cooldown_remaining("gemini") == 0  # provider itself still usable
    # the next request does not contact the cooled-down model at all
    before = len(fake_ai.completion_requests("gemini"))
    assert (await manager.complete(REQ)).model == "gemini-2.0-flash-lite"
    sent = fake_ai.completion_requests("gemini")[before:]
    assert len(sent) == 1 and "gemini-2.0-flash-lite" in sent[0].url.path


async def test_daily_quota_per_model_without_retry(manager, fake_ai, settings):
    # Real Gemini free tier: quotas are per model, e.g. 20 requests/day.
    fake_ai.queue("gemini", error_response(429, "Generate content requests per day limit exceeded on Free Tier"))
    result = await manager.complete(REQ)
    assert (result.provider, result.model) == ("gemini", "gemini-2.0-flash-lite")
    assert manager.cooldown_remaining("gemini", "gemini-2.5-flash") > settings.ai_quota_cooldown_seconds - 5
    assert manager.models_cooling_down("gemini").keys() == {"gemini-2.5-flash"}


async def test_all_models_of_provider_exhausted_falls_back(manager, fake_ai):
    fake_ai.queue("gemini", *[error_response(429, "requests per day limit exceeded")] * 2)
    assert (await manager.complete(REQ)).provider == "groq"
    # gemini now has no usable model: it is skipped without any request
    before = len(fake_ai.completion_requests("gemini"))
    assert (await manager.complete(REQ)).provider == "groq"
    assert len(fake_ai.completion_requests("gemini")) == before


async def test_pinned_model_in_cooldown_is_not_sent(manager, fake_ai):
    fake_ai.queue("gemini", error_response(429, "requests per day limit exceeded"))
    await manager.complete(REQ, AIContext(provider="gemini", model="gemini-2.5-flash"))
    before = len(fake_ai.completion_requests("gemini"))
    result = await manager.complete(REQ, AIContext(provider="gemini", model="gemini-2.5-flash"))
    assert result.provider == "groq" and len(fake_ai.completion_requests("gemini")) == before
    assert manager.cooldown_remaining("gemini") == 0  # not escalated to the whole provider


async def test_listed_but_unservable_model_is_parked(manager, fake_ai):
    # Real Gemini behaviour: listed by /models, but generateContent returns 404.
    fake_ai.queue("gemini", error_response(404, "This model is no longer available to new users."))
    assert (await manager.complete(REQ)).model == "gemini-2.0-flash-lite"
    before = len(fake_ai.completion_requests("gemini"))
    assert (await manager.complete(REQ)).model == "gemini-2.0-flash-lite"
    assert len(fake_ai.completion_requests("gemini")) == before + 1  # 2.5-flash not retried
    assert "gemini-2.5-flash" in manager.models_cooling_down("gemini")


async def test_openrouter_quota_is_account_wide(tmp_path, db, fake_ai):
    manager = build_manager(make_settings(tmp_path, ai_provider_priority="openrouter,groq"), db, fake_ai)
    fake_ai.queue("openrouter", error_response(429, "Rate limit exceeded: free-models-per-day"))
    assert (await manager.complete(REQ)).provider == "groq"
    assert manager.cooldown_remaining("openrouter") > 0


async def test_auth_error_not_retried(manager, fake_ai, db):
    fake_ai.queue("gemini", error_response(401, "bad key"))
    assert (await manager.complete(REQ)).provider == "groq"
    assert len(fake_ai.completion_requests("gemini")) == 1
    assert [(r.provider, r.status, r.error_kind) for r in usage_rows(db)][0] == ("gemini", "error", "auth")


async def test_all_providers_fail_reports_every_attempt(manager, fake_ai):
    for name in ("gemini", "groq", "ollama", "openrouter"):
        fake_ai.queue(name, *[error_response(401, "bad key")] * 3)
    with pytest.raises(AIUnavailableError) as info:
        await manager.complete(REQ)
    attempts = info.value.details["attempts"]
    assert [a["provider"] for a in attempts] == ["gemini", "groq", "ollama", "openrouter"]
    assert all(a["error_kind"] == "auth" for a in attempts)


async def test_no_fallback_when_disabled(manager, fake_ai):
    fake_ai.queue("groq", error_response(401, "bad key"))
    with pytest.raises(AIUnavailableError):
        await manager.complete(REQ, AIContext(provider="groq", allow_fallback=False))
    assert fake_ai.completion_requests("gemini") == []


async def test_nothing_configured(tmp_path, db, fake_ai):
    settings = make_settings(tmp_path, gemini_api_key=None, groq_api_key=None, openrouter_api_key=None,
                             ollama_enabled=False)
    manager = build_manager(settings, db, fake_ai)
    with pytest.raises(AIUnavailableError, match="No AI provider is currently usable") as info:
        await manager.complete(REQ)
    assert len(info.value.details["skipped"]) == 4
    assert fake_ai.requests == []


async def test_local_only_never_contacts_external_providers(manager, fake_ai):
    result = await manager.complete(REQ, AIContext(local_only=True, provider="gemini"))
    assert result.provider == "ollama"
    external = [r for r in fake_ai.requests if r.url.host != "localhost"]
    assert external == []


async def test_local_only_without_local_provider_fails_safely(tmp_path, db, fake_ai):
    settings = make_settings(tmp_path, ollama_enabled=False)
    manager = build_manager(settings, db, fake_ai)
    with pytest.raises(AIUnavailableError):
        await manager.complete(REQ, AIContext(local_only=True))
    assert fake_ai.requests == []


async def test_daily_budget_skips_provider(tmp_path, db, fake_ai):
    settings = make_settings(tmp_path, ai_provider_daily_request_budget="gemini=2,groq=0")
    manager = build_manager(settings, db, fake_ai)
    assert [(await manager.complete(REQ)).provider for _ in range(3)] == ["gemini", "gemini", "groq"]


async def test_unknown_or_paid_model_is_rejected(manager, fake_ai):
    with pytest.raises(ModelNotAvailableError):
        await manager.validate_selection("openrouter", "openai/gpt-4o")  # paid model is filtered out
    info = await manager.validate_selection("openrouter", "meta-llama/llama-3.3-70b-instruct:free")
    assert info.is_free
    # A stale preferred model falls back instead of being sent blindly.
    result = await manager.complete(REQ, AIContext(provider="groq", model="does-not-exist"))
    assert result.provider == "gemini"
    assert fake_ai.completion_requests("groq") == []


class Plan(BaseModel):
    name: str
    files: list[str]


async def test_structured_json_output(manager, fake_ai):
    fake_ai.text["gemini"] = '```json\n{"name": "todo", "files": ["main.py"]}\n```'
    out = await manager.complete_json(REQ, Plan)
    assert out.data == Plan(name="todo", files=["main.py"])
    assert out.attempts == 1


async def test_structured_json_repair_then_fail(manager, fake_ai, settings):
    fake_ai.queue("gemini", httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": '{"name": "x"}'}]}, "finishReason": "STOP"}]}))
    fake_ai.text["gemini"] = '{"name": "x", "files": []}'
    out = await manager.complete_json(REQ, Plan)
    assert out.attempts == 2 and out.data.files == []
    repair_body = fake_ai.completion_requests("gemini")[-1].content.decode()
    assert "not valid for the schema" in repair_body

    fake_ai.text["gemini"] = "not json at all"
    with pytest.raises(AIResponseError):
        await manager.complete_json(REQ, Plan)


async def test_stream_events_and_fallback_before_first_token(manager, fake_ai, db):
    fake_ai.queue("gemini", error_response(401, "bad key"))
    events = [e async for e in manager.stream(REQ)]
    assert events[0] == {"type": "start", "provider": "groq", "model": "llama-3.3-70b-versatile"}
    assert "".join(e["text"] for e in events if e["type"] == "delta") == "Hello from Groq"
    assert events[-1]["type"] == "end" and events[-1]["usage"] == {"input_tokens": 10, "output_tokens": 4}
    assert [r.status for r in usage_rows(db)] == ["error", "success"]


async def test_stream_all_unavailable_yields_error_event(tmp_path, db, fake_ai):
    manager = build_manager(make_settings(tmp_path, gemini_api_key=None, groq_api_key=None,
                                          openrouter_api_key=None, ollama_enabled=False), db, fake_ai)
    events = [e async for e in manager.stream(REQ)]
    assert events == [events[0]] and events[0]["type"] == "error" and events[0]["code"] == "ai_unavailable"


async def test_status_reports_availability(manager, fake_ai):
    fake_ai.models_outcome["ollama"] = httpx.ConnectError("refused")
    status = {p["name"]: p for p in await manager.status(refresh=True)}
    assert status["gemini"]["available"] and status["groq"]["available"]
    assert not status["ollama"]["available"] and not status["ollama"]["reachable"]
    assert status["gemini"]["requests_today"] == 0
    fake_ai.models_outcome["groq"] = error_response(401, "Invalid API Key")
    status = {p["name"]: p for p in await manager.status(refresh=True)}
    assert status["groq"]["reachable"] and not status["groq"]["available"]


def test_model_ranking_heuristic():
    ids = ["gemini-2.0-flash-lite", "gemini-2.5-flash-preview-05-20", "gemini-2.5-flash", "gemini-2.0-flash"]
    assert sorted(ids, key=lambda m: rank_key("gemini", m))[0] == "gemini-2.5-flash"
    groq = ["llama-3.1-8b-instant", "llama-3.3-70b-versatile", "compound-beta"]
    assert sorted(groq, key=lambda m: rank_key("groq", m))[0] == "llama-3.3-70b-versatile"


async def test_ai_on_this_computer_is_never_set_aside_and_failures_say_so(manager, fake_ai, settings):
    from app.core.plain_errors import AI_LOCAL, ai_problem
    fake_ai.queue("ollama", *[error_response(500, "model crashed")] * 30)
    local = AIContext(local_only=True)
    for _ in range(3):  # more failures than would set an online service aside
        with pytest.raises(AIUnavailableError) as info:
            await manager.complete(REQ, local)
    assert info.value.details.get("local") is True
    assert ai_problem(info.value) == AI_LOCAL  # not "the AI services are busy"
    assert not any(k.startswith("ollama") for k in manager._cooldown_until)
    fake_ai.queues["ollama"].clear()  # fixed on the person's side: the next try goes straight to it
    assert (await manager.complete(REQ, local)).provider == "ollama"
