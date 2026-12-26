"""Ollama: local inference, no API key, no data leaves the machine.

This is the only provider allowed for local-only (sensitive) work.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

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


# Room for a thinking model's reasoning on top of the answer itself (the reasoning counts toward num_predict).
THINKING_ROOM_TOKENS = 2048


class OllamaProvider(BaseProvider):
    name = "ollama"
    display_name = "Ollama (local)"
    is_local = True
    cost_note = "Runs on this machine; free."

    @property
    def enabled(self) -> bool:
        return self.settings.ollama_enabled

    @property
    def base_url(self) -> str:
        return self.settings.ollama_base_url.rstrip("/") + "/"

    def is_configured(self) -> bool:
        return bool(self.settings.ollama_base_url)

    def configured_default_model(self) -> str:
        return self.settings.ollama_default_model

    async def _thinks(self, model: str) -> bool:
        """Does this model reason before answering (e.g. Qwen3)? Asked once per model; unknown means no."""
        cache: dict[str, bool] = self.__dict__.setdefault("_thinking", {})
        if model not in cache:
            try:
                data = self._json(await self._request("POST", "api/show", json={"model": model},
                                                      timeout=self.settings.ai_health_timeout_seconds))
                cache[model] = "thinking" in (data.get("capabilities") or [])
            except ProviderError:
                return False  # not remembered: ask again next time
        return cache[model]

    async def list_models(self) -> list[ModelInfo]:
        data = self._json(await self._request("GET", "api/tags", timeout=self.settings.ai_health_timeout_seconds))
        models = []
        for item in data.get("models", []):
            model_id = str(item.get("name") or item.get("model") or "")
            if not model_id or "embed" in model_id.lower():
                continue
            details = item.get("details") or {}
            models.append(
                ModelInfo(
                    id=model_id,
                    provider=self.name,
                    display_name=f"{model_id} ({details.get('parameter_size', '?')})",
                    is_free=True,
                    is_local=True,
                )
            )
        return models

    def _payload(self, request: CompletionRequest, model: str, *, stream: bool, thinks: bool = False) -> dict[str, Any]:
        limit = request.max_output_tokens
        payload: dict[str, Any] = {
            "model": model,
            "messages": [m.model_dump() for m in request.messages],
            "stream": stream,
            "options": {"temperature": request.temperature, "num_predict": limit},
        }
        if request.json_mode:
            payload["format"] = "json"
        if thinks:
            if request.json_mode:
                # The JSON format keeps the answer clean; reasoning first would use up the limit and leave it empty.
                payload["think"] = False
            elif limit:
                # Plain answers (code): with thinking off, such models write their reasoning into the answer. Leave
                # it on (Ollama returns it separately, and it is not used) and give it room.
                payload["options"]["num_predict"] = limit + THINKING_ROOM_TOKENS
        return payload

    @staticmethod
    def _usage(data: dict[str, Any]) -> TokenUsage:
        return TokenUsage(input_tokens=data.get("prompt_eval_count"), output_tokens=data.get("eval_count"))

    async def complete(self, request: CompletionRequest, model: str) -> CompletionResult:
        started = time.perf_counter()
        payload = self._payload(request, model, stream=False, thinks=await self._thinks(model))
        data = self._json(await self._request("POST", "api/chat", json=payload))
        if data.get("error"):
            raise ProviderError(self.name, ErrorKind.SERVER, self._clean(str(data["error"])))
        text = (data.get("message") or {}).get("content") or ""
        finish = data.get("done_reason")
        self._ensure_text(text, finish)
        return CompletionResult(
            provider=self.name,
            model=model,
            text=text,
            finish_reason=finish,
            usage=self._usage(data),
            latency_ms=int((time.perf_counter() - started) * 1000),
        )

    async def stream(self, request: CompletionRequest, model: str) -> AsyncIterator[StreamChunk]:
        # Ollama streams newline-delimited JSON, not SSE.
        payload = self._payload(request, model, stream=True, thinks=await self._thinks(model))
        async for line in self._open_stream("api/chat", payload):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except ValueError as exc:
                raise ProviderError(self.name, ErrorKind.INVALID_RESPONSE, "malformed stream chunk") from exc
            if data.get("error"):
                raise ProviderError(self.name, ErrorKind.SERVER, self._clean(str(data["error"])))
            text = (data.get("message") or {}).get("content") or ""
            if text:
                yield StreamChunk(text=text)
            if data.get("done"):
                yield StreamChunk(finish_reason=data.get("done_reason"), usage=self._usage(data))
                return
