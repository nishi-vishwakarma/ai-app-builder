"""Provider adapters against mocked HTTP APIs (MOCKED — no network)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.services.llm.base_provider import ChatMessage, CompletionRequest, ErrorKind, ProviderError
from app.services.llm.gemini_provider import GeminiProvider
from app.services.llm.groq_provider import GroqProvider
from app.services.llm.ollama_provider import OllamaProvider
from app.services.llm.openrouter_provider import OpenRouterProvider, is_free_pricing
from tests.conftest import FAKE_GEMINI_KEY, FAKE_GROQ_KEY, make_settings
from tests.fakes import error_response

pytestmark = pytest.mark.anyio

REQ = CompletionRequest(
    messages=[ChatMessage(role="system", content="be brief"), ChatMessage(role="user", content="hi")],
    max_output_tokens=64,
)


def make(cls, settings, fake_ai):
    return cls(settings, transport=fake_ai.transport())


# ---- model discovery & free-only filtering -----------------------------------------------


async def test_gemini_models_filtered_to_free_flash_family(settings, fake_ai):
    ids = [m.id for m in await make(GeminiProvider, settings, fake_ai).list_models()]
    assert ids == ["gemini-2.5-flash", "gemini-2.0-flash-lite"]  # no pro, tts, embedding


async def test_groq_models_exclude_non_chat_and_inactive(settings, fake_ai):
    ids = [m.id for m in await make(GroqProvider, settings, fake_ai).list_models()]
    assert ids == ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]


async def test_openrouter_lists_only_zero_priced_text_models(settings, fake_ai):
    ids = [m.id for m in await make(OpenRouterProvider, settings, fake_ai).list_models()]
    assert ids == ["meta-llama/llama-3.3-70b-instruct:free"]


def test_is_free_pricing():
    assert is_free_pricing({"prompt": "0", "completion": "0"})
    assert not is_free_pricing({"prompt": "0", "completion": "0.000001"})
    assert not is_free_pricing({"prompt": "-1", "completion": "-1"})
    assert not is_free_pricing({})
    assert not is_free_pricing(None)


async def test_ollama_models_exclude_embeddings(settings, fake_ai):
    models = await make(OllamaProvider, settings, fake_ai).list_models()
    assert [m.id for m in models] == ["qwen2.5-coder:1.5b"]
    assert models[0].is_local


# ---- completions, token usage, request shape ---------------------------------------------


async def test_gemini_complete_and_request_shape(settings, fake_ai):
    provider = make(GeminiProvider, settings, fake_ai)
    result = await provider.complete(REQ.model_copy(update={"json_mode": True}), "gemini-2.5-flash")
    assert result.text == "Hello from Gemini"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (12, 5)
    sent = fake_ai.completion_requests("gemini")[0]
    assert FAKE_GEMINI_KEY not in str(sent.url)  # key in header, never in URL
    assert sent.headers["x-goog-api-key"] == FAKE_GEMINI_KEY
    body = json.loads(sent.content)
    assert body["systemInstruction"]["parts"][0]["text"] == "be brief"
    assert body["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
    assert body["generationConfig"]["responseMimeType"] == "application/json"


async def test_groq_complete_and_request_shape(settings, fake_ai):
    provider = make(GroqProvider, settings, fake_ai)
    result = await provider.complete(REQ.model_copy(update={"json_mode": True}), "llama-3.1-8b-instant")
    assert result.text == "Hello from Groq"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (10, 4)
    sent = fake_ai.completion_requests("groq")[0]
    assert sent.headers["authorization"] == f"Bearer {FAKE_GROQ_KEY}"
    body = json.loads(sent.content)
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_completion_tokens"] == 64


async def test_ollama_complete(settings, fake_ai):
    result = await make(OllamaProvider, settings, fake_ai).complete(REQ, "qwen2.5-coder:1.5b")
    assert result.text == "Hello from Ollama"
    assert (result.usage.input_tokens, result.usage.output_tokens) == (9, 3)


async def test_openrouter_complete(settings, fake_ai):
    result = await make(OpenRouterProvider, settings, fake_ai).complete(REQ, "meta-llama/llama-3.3-70b-instruct:free")
    assert result.text == "Hello from OpenRouter"


# ---- streaming -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cls", "model", "expected_usage"),
    [
        (GeminiProvider, "gemini-2.5-flash", (12, 5)),
        (GroqProvider, "llama-3.1-8b-instant", (10, 4)),
        (OpenRouterProvider, "meta-llama/llama-3.3-70b-instruct:free", (10, 4)),
        (OllamaProvider, "qwen2.5-coder:1.5b", (9, 3)),
    ],
)
async def test_streaming(settings, fake_ai, cls, model, expected_usage):
    provider = make(cls, settings, fake_ai)
    chunks = [c async for c in provider.stream(REQ, model)]
    text = "".join(c.text for c in chunks)
    assert text == fake_ai.text[provider.name]
    usage = chunks[-1].usage
    assert (usage.input_tokens, usage.output_tokens) == expected_usage


async def test_stream_http_error_is_mapped(settings, fake_ai):
    fake_ai.queue("groq", error_response(429, "Rate limit reached", headers={"retry-after": "3"}))
    with pytest.raises(ProviderError) as info:
        [c async for c in make(GroqProvider, settings, fake_ai).stream(REQ, "llama-3.1-8b-instant")]
    assert info.value.kind == ErrorKind.RATE_LIMITED and info.value.retry_after == 3


# ---- error mapping -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "kind"),
    [
        (error_response(429, "Rate limit reached for requests per minute", headers={"retry-after": "7"}), ErrorKind.RATE_LIMITED),
        (error_response(429, "Rate limit reached for model on tokens per day (TPD)"), ErrorKind.QUOTA_EXHAUSTED),
        (error_response(401, "Invalid API Key"), ErrorKind.AUTH),
        (error_response(404, "model not found"), ErrorKind.MODEL_NOT_FOUND),
        (error_response(400, "bad"), ErrorKind.BAD_REQUEST),
        (error_response(503, "overloaded"), ErrorKind.SERVER),
        (httpx.ReadTimeout("slow"), ErrorKind.TIMEOUT),
        (httpx.ConnectError("refused"), ErrorKind.CONNECTION),
        (httpx.Response(200, text="<html>not json</html>"), ErrorKind.INVALID_RESPONSE),
        (httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}),
         ErrorKind.INVALID_RESPONSE),
    ],
)
async def test_error_mapping(settings, fake_ai, outcome, kind):
    fake_ai.queue("groq", outcome)
    with pytest.raises(ProviderError) as info:
        await make(GroqProvider, settings, fake_ai).complete(REQ, "llama-3.1-8b-instant")
    assert info.value.kind == kind


async def test_gemini_retry_delay_and_daily_quota_parsing(settings, fake_ai):
    body = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded",
                      "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                   "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
                                  {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "41s"}]}}
    fake_ai.queue("gemini", httpx.Response(429, json=body))
    with pytest.raises(ProviderError) as info:
        await make(GeminiProvider, settings, fake_ai).complete(REQ, "gemini-2.5-flash")
    assert info.value.kind == ErrorKind.QUOTA_EXHAUSTED
    assert info.value.retry_after == 41


async def test_gemini_invalid_key_400_maps_to_auth(settings, fake_ai):
    # Real shape observed from the live API with an invalid key.
    body = {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                      "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}}
    fake_ai.models_outcome["gemini"] = httpx.Response(400, json=body)
    health = await make(GeminiProvider, settings, fake_ai).check_health()
    assert health.error_kind == ErrorKind.AUTH


async def test_gemini_blocked_prompt(settings, fake_ai):
    fake_ai.queue("gemini", httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(ProviderError) as info:
        await make(GeminiProvider, settings, fake_ai).complete(REQ, "gemini-2.5-flash")
    assert info.value.kind == ErrorKind.BAD_REQUEST and "SAFETY" in info.value.message


async def test_openrouter_402_never_treated_as_retryable(settings, fake_ai):
    fake_ai.queue("openrouter", error_response(402, "Insufficient credits"))
    with pytest.raises(ProviderError) as info:
        await make(OpenRouterProvider, settings, fake_ai).complete(REQ, "meta-llama/llama-3.3-70b-instruct:free")
    assert info.value.kind == ErrorKind.QUOTA_EXHAUSTED


async def test_error_code_included_in_message(settings, fake_ai):
    # Real Groq body for an expired key.
    fake_ai.queue("groq", httpx.Response(401, json={"error": {
        "message": "Invalid API Key", "type": "invalid_request_error", "code": "expired_api_key"}}))
    with pytest.raises(ProviderError) as info:
        await make(GroqProvider, settings, fake_ai).complete(REQ, "llama-3.1-8b-instant")
    assert info.value.message == "Invalid API Key (expired_api_key)"


async def test_gemini_thinking_model_token_count(settings, fake_ai):
    fake_ai.queue("gemini", httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": "pong"}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 8, "thoughtsTokenCount": 30}}))
    result = await make(GeminiProvider, settings, fake_ai).complete(REQ, "gemini-2.5-flash")
    assert (result.usage.input_tokens, result.usage.output_tokens) == (8, 30)


async def test_api_key_echoed_in_error_is_redacted(settings, fake_ai):
    fake_ai.queue("groq", error_response(401, f"Invalid API Key: {FAKE_GROQ_KEY}"))
    with pytest.raises(ProviderError) as info:
        await make(GroqProvider, settings, fake_ai).complete(REQ, "llama-3.1-8b-instant")
    assert FAKE_GROQ_KEY not in str(info.value)


async def test_unconfigured_provider_makes_no_request(tmp_path, fake_ai):
    settings = make_settings(tmp_path, groq_api_key=None)
    provider = make(GroqProvider, settings, fake_ai)
    assert not provider.is_configured()
    with pytest.raises(ProviderError) as info:
        await provider.complete(REQ, "llama-3.1-8b-instant")
    assert info.value.kind == ErrorKind.NOT_CONFIGURED
    assert fake_ai.requests == []
    health = await provider.check_health()
    assert health.configured is False and health.reachable is False


async def test_health_checks(settings, fake_ai):
    health = await make(OpenRouterProvider, settings, fake_ai).check_health()
    assert health.reachable and health.details["is_free_tier"] is True
    fake_ai.models_outcome["ollama"] = httpx.ConnectError("refused")
    health = await make(OllamaProvider, settings, fake_ai).check_health()
    assert not health.reachable and health.error_kind == ErrorKind.CONNECTION
    fake_ai.models_outcome["groq"] = error_response(401, "Invalid API Key")
    health = await make(GroqProvider, settings, fake_ai).check_health()
    assert health.reachable and health.error_kind == ErrorKind.AUTH


# ---- Ollama thinking models (e.g. Qwen3) ------------------------------------------------------


def _ollama_with(settings, capabilities):
    """An Ollama fake: records each chat request; answers /api/show with the given capabilities."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"capabilities": capabilities})
        body = json.loads(request.content)
        sent.append(body)
        return httpx.Response(200, json={"message": {"content": "{}" if body.get("format") else "<p>hi</p>"},
                                         "done": True, "done_reason": "stop"})

    return OllamaProvider(settings, transport=httpx.MockTransport(handler)), sent


async def test_ollama_thinking_model_answers_json_without_thinking(settings):
    provider, sent = _ollama_with(settings, ["completion", "thinking"])
    await provider.complete(REQ.model_copy(update={"json_mode": True}), "qwen3:4b")
    assert sent[0]["think"] is False and sent[0]["format"] == "json"
    assert sent[0]["options"]["num_predict"] == 64


async def test_ollama_thinking_model_gets_room_to_think_for_plain_answers(settings):
    provider, sent = _ollama_with(settings, ["completion", "thinking"])
    result = await provider.complete(REQ, "qwen3:4b")
    assert result.text == "<p>hi</p>"
    assert "think" not in sent[0]  # off would put its reasoning into the code
    assert sent[0]["options"]["num_predict"] == 64 + 2048


async def test_ollama_other_models_are_asked_as_before(settings):
    provider, sent = _ollama_with(settings, ["completion"])
    await provider.complete(REQ.model_copy(update={"json_mode": True}), "llama3.2:3b")
    await provider.complete(REQ, "llama3.2:3b")
    assert all("think" not in s for s in sent)
    assert [s["options"]["num_predict"] for s in sent] == [64, 64]


def test_ai_on_this_computer_gets_a_longer_time_limit(settings):
    local = OllamaProvider(settings).client().timeout
    online = GroqProvider(settings).client().timeout
    assert local.read == settings.ai_local_request_timeout_seconds == 1800
    assert online.read == settings.ai_request_timeout_seconds == 90
