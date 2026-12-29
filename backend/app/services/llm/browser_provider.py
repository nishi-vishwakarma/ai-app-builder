"""AI on the user's computer, reached through their own open browser tab (see browser_relay).

Used when this app runs on a server that cannot reach the user's computer itself. The tab passes each request to
the user's Ollama or LM Studio and sends back the answer; nothing goes to an online AI service. The model is the
one the user chose in their browser, so this provider lists a single entry for it.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextvars import ContextVar
from typing import Any

from app.core.config import Settings
from app.services.llm.base_provider import (
    BaseProvider,
    CompletionRequest,
    CompletionResult,
    ErrorKind,
    ModelInfo,
    ProviderError,
    StreamChunk,
    TokenUsage,
)
from app.services.llm.browser_relay import BrowserRelay

# Who the current AI request is for (set by the provider manager around each call).
current_ai_user: ContextVar[int | None] = ContextVar("current_ai_user", default=None)

MODEL_ID = "your-computer"
MAX_ANSWER_CHARS = 1_000_000


class BrowserProvider(BaseProvider):
    name = "browser"
    display_name = "Your computer (through this browser)"
    is_local = True
    cost_note = "Runs on your own computer; free. Keep this app open in your browser while it works."

    def __init__(self, settings: Settings, transport: Any = None) -> None:
        super().__init__(settings, transport)
        self.relay = BrowserRelay()
        self.relay.reconnect_seconds = settings.browser_ai_reconnect_seconds

    @property
    def enabled(self) -> bool:
        return self.settings.browser_ai_active

    @property
    def base_url(self) -> str:
        return "http://browser.invalid/"  # never called: requests travel through the relay

    def is_configured(self) -> bool:
        return True

    def configured_default_model(self) -> str:
        return MODEL_ID

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id=MODEL_ID, provider=self.name, display_name="The model you chose on your computer",
                          is_free=True, is_local=True)]

    async def complete(self, request: CompletionRequest, model: str) -> CompletionResult:
        user_id = current_ai_user.get()
        if not self.enabled:
            raise ProviderError(self.name, ErrorKind.NOT_CONFIGURED, f"{self.display_name} is switched off")
        if user_id is None or not await self.relay.wait_connected(user_id):
            raise ProviderError(self.name, ErrorKind.NOT_CONFIGURED,
                                "your computer is not connected: keep this app open in your browser, with your AI "
                                "(Ollama or LM Studio) running and set up in Settings")
        payload = {
            "messages": [m.model_dump() for m in request.messages],
            "max_tokens": request.max_output_tokens,
            "temperature": request.temperature,
            "json": request.json_mode,
        }
        started = time.perf_counter()
        try:
            answer = await self.relay.ask(user_id, payload, timeout=self.settings.browser_ai_timeout_seconds)
        except TimeoutError:
            raise ProviderError(self.name, ErrorKind.BAD_REQUEST, "the AI on your computer did not answer in time") from None
        except ConnectionError:
            raise ProviderError(self.name, ErrorKind.NOT_CONFIGURED,
                                "your browser tab was closed before it could pass on the request") from None
        if answer.get("error"):
            raise ProviderError(self.name, ErrorKind.BAD_REQUEST,
                                "the AI on your computer failed: " + self._clean(str(answer["error"]), 300))
        text = str(answer.get("text") or "")[:MAX_ANSWER_CHARS]
        finish = answer.get("finish_reason")
        self._ensure_text(text, finish)
        return CompletionResult(
            provider=self.name, model=model, text=text, finish_reason=finish if isinstance(finish, str) else None,
            usage=TokenUsage(input_tokens=_int(answer.get("input_tokens")), output_tokens=_int(answer.get("output_tokens"))),
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

    async def stream(self, request: CompletionRequest, model: str) -> AsyncIterator[StreamChunk]:
        result = await self.complete(request, model)  # the answer arrives whole
        yield StreamChunk(text=result.text)
        yield StreamChunk(finish_reason=result.finish_reason, usage=result.usage)

    async def _health_probe(self) -> dict[str, Any]:
        return {"model_count": 1, "through_browser": True}


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None
