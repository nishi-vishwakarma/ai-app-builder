"""Common interface for every AI provider.

Providers speak to their HTTP APIs directly via ``httpx`` (no vendor SDKs):
fewer dependencies, one consistent error model and full control over what is
sent. Every provider error is normalised into ``ProviderError`` with an
``ErrorKind`` so the provider manager can decide whether to retry, cool the
provider down, or fall through to the next one.
"""

from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from app.core.config import Settings
from app.core.logging import redact


class ErrorKind(StrEnum):
    NOT_CONFIGURED = "not_configured"
    AUTH = "auth"
    RATE_LIMITED = "rate_limited"  # transient 429: retry later
    QUOTA_EXHAUSTED = "quota_exhausted"  # daily/monthly quota: stop using provider for a while
    TIMEOUT = "timeout"
    CONNECTION = "connection"
    SERVER = "server"
    BAD_REQUEST = "bad_request"
    MODEL_NOT_FOUND = "model_not_found"
    INVALID_RESPONSE = "invalid_response"
    BUDGET_EXCEEDED = "budget_exceeded"  # application budget, not the provider's


# Account, organization and user ids that services put in their error messages: not secret, but not ours to show.
_ACCOUNT_IDS = re.compile(r"\b(?:org|user|acct|account)_[A-Za-z0-9]{8,}\b|"
                          r"(?<=account )['`\"]?[A-Za-z0-9_\-]{16,}['`\"]?", re.IGNORECASE)


def hide_account_ids(text: str) -> str:
    return _ACCOUNT_IDS.sub("[id hidden]", text)


def _inner_message(raw: Any) -> str:
    """The readable part of an error a service passed along (text, or JSON with a message/detail)."""
    text = str(raw)
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return text
    if isinstance(data, dict):
        err = data.get("error")
        found = (err.get("message") if isinstance(err, dict) else err) or data.get("detail") or data.get("message")
        if found:
            return str(found)
    return text


RETRYABLE_KINDS = {ErrorKind.TIMEOUT, ErrorKind.CONNECTION, ErrorKind.SERVER, ErrorKind.INVALID_RESPONSE}


class ProviderError(Exception):
    def __init__(
        self,
        provider: str,
        kind: ErrorKind,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.provider = provider
        self.kind = kind
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after

    def __str__(self) -> str:
        return f"[{self.provider}:{self.kind}] {self.message}"


# ---- data contracts ------------------------------------------------------------


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class CompletionRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_output_tokens: int = Field(default=2048, ge=1, le=65536)
    json_mode: bool = False


class TokenUsage(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None


class CompletionResult(BaseModel):
    provider: str
    model: str
    text: str
    finish_reason: str | None = None
    usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: int = 0


class StreamChunk(BaseModel):
    text: str = ""
    finish_reason: str | None = None
    usage: TokenUsage | None = None


class ModelInfo(BaseModel):
    id: str
    provider: str
    display_name: str | None = None
    context_window: int | None = None
    is_free: bool = True
    is_local: bool = False
    supports_json: bool = True
    supports_streaming: bool = True


class ProviderHealth(BaseModel):
    provider: str
    configured: bool
    reachable: bool
    latency_ms: int | None = None
    error: str | None = None
    error_kind: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


# ---- base class ------------------------------------------------------------------


class BaseProvider(ABC):
    name: str = "base"
    display_name: str = "Base"
    is_local: bool = False
    # Pricing note shown to users; providers never auto-select paid endpoints.
    cost_note: str = ""
    # True when rate limits/quotas apply per model (so another model may still work).
    rate_limits_per_model: bool = True

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    # -- configuration ----------------------------------------------------------
    @property
    @abstractmethod
    def enabled(self) -> bool: ...

    @abstractmethod
    def is_configured(self) -> bool:
        """True when credentials/endpoint are present (not that it is reachable)."""

    def allows_paid_models(self) -> bool:
        """True only when the owner has named paid models for this service; they are tried after every free one."""
        return False

    @property
    @abstractmethod
    def base_url(self) -> str: ...

    def configured_default_model(self) -> str:
        return ""

    def _headers(self) -> dict[str, str]:
        return {}

    def _secrets(self) -> list[str]:
        return []

    # -- HTTP plumbing -------------------------------------------------------------
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            limit = (self.settings.ai_local_request_timeout_seconds if self.is_local
                     else self.settings.ai_request_timeout_seconds)
            timeout = httpx.Timeout(limit, connect=self.settings.ai_connect_timeout_seconds)
            self._client = httpx.AsyncClient(
                base_url=self.base_url, timeout=timeout, transport=self._transport, headers=self._headers()
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _clean(self, text: str, limit: int = 500) -> str:
        return hide_account_ids(redact(text, self._secrets()))[:limit]

    def _require_configured(self) -> None:
        if not self.enabled:
            raise ProviderError(self.name, ErrorKind.NOT_CONFIGURED, f"{self.display_name} is disabled")
        if not self.is_configured():
            raise ProviderError(self.name, ErrorKind.NOT_CONFIGURED, f"{self.display_name} is not configured")

    async def _request(self, method: str, url: str, *, timeout: float | None = None, **kwargs: Any) -> httpx.Response:
        self._require_configured()
        try:
            response = await self.client().request(
                method, url, timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT, **kwargs
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, ErrorKind.TIMEOUT, f"request timed out ({type(exc).__name__})") from exc
        except httpx.TransportError as exc:
            raise ProviderError(
                self.name, ErrorKind.CONNECTION, f"cannot reach {self.display_name}: {self._clean(str(exc), 200)}"
            ) from exc
        if response.status_code >= 400:
            self._raise_for_response(response)
        return response

    def _raise_for_response(self, response: httpx.Response) -> None:
        status = response.status_code
        body = response.text
        message = self._clean(self._extract_error_message(body) or body or response.reason_phrase)
        retry_after = self._retry_after(response, body)
        if status == 429:
            kind = ErrorKind.QUOTA_EXHAUSTED if self._is_quota_exhausted(body) else ErrorKind.RATE_LIMITED
        elif status in (401, 403):
            kind = ErrorKind.AUTH
        elif status == 404:
            kind = ErrorKind.MODEL_NOT_FOUND
        elif status in (408, 504):
            kind = ErrorKind.TIMEOUT
        elif status >= 500:
            kind = ErrorKind.SERVER
        else:
            kind = ErrorKind.BAD_REQUEST
        raise ProviderError(self.name, kind, message, status_code=status, retry_after=retry_after)

    @staticmethod
    def _extract_error_message(body: str) -> str | None:
        try:
            data = json.loads(body)
        except (ValueError, TypeError):
            return None
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or err)
                code = err.get("code") or err.get("status")
                # e.g. Groq: "Invalid API Key" + code "expired_api_key" tells the user what to fix.
                if isinstance(code, str) and code.lower() not in message.lower():
                    message = f"{message} ({code})"
                # OpenRouter: "Provider returned error" + the real reason from the service it used, in metadata.
                meta = err.get("metadata")
                if isinstance(meta, dict) and meta.get("raw"):
                    who = meta.get("provider_name")
                    message = f"{message}: {(str(who) + ': ') if who else ''}{_inner_message(meta['raw'])}"
                return message
            if isinstance(err, str):
                return err
        return None

    @staticmethod
    def _retry_after(response: httpx.Response, body: str) -> float | None:
        header = response.headers.get("retry-after")
        if header:
            try:
                return max(0.0, float(header))
            except ValueError:
                return None
        return None

    def _is_quota_exhausted(self, body: str) -> bool:
        lowered = body.lower()
        return any(marker in lowered for marker in ("per day", "per-day", "perday", "daily", "quota exceeded for metric"))

    # -- operations ---------------------------------------------------------------
    @abstractmethod
    async def list_models(self) -> list[ModelInfo]:
        """Models this provider offers *that are free to use*. Paid models are excluded."""

    async def check_health(self) -> ProviderHealth:
        if not self.enabled or not self.is_configured():
            return ProviderHealth(
                provider=self.name,
                configured=False,
                reachable=False,
                error="disabled" if not self.enabled else "not configured",
                error_kind=ErrorKind.NOT_CONFIGURED,
            )
        started = time.perf_counter()
        try:
            details = await self._health_probe()
        except ProviderError as exc:
            return ProviderHealth(
                provider=self.name,
                configured=True,
                reachable=exc.kind not in (ErrorKind.CONNECTION, ErrorKind.TIMEOUT),
                latency_ms=int((time.perf_counter() - started) * 1000),
                error=exc.message,
                error_kind=exc.kind,
            )
        return ProviderHealth(
            provider=self.name,
            configured=True,
            reachable=True,
            latency_ms=int((time.perf_counter() - started) * 1000),
            details=details,
        )

    async def _health_probe(self) -> dict[str, Any]:
        """Cheap authenticated call that does not consume generation quota."""
        models = await self.list_models()
        return {"model_count": len(models)}

    @abstractmethod
    async def complete(self, request: CompletionRequest, model: str) -> CompletionResult: ...

    @abstractmethod
    def stream(self, request: CompletionRequest, model: str) -> AsyncIterator[StreamChunk]: ...

    # -- streaming helpers ----------------------------------------------------------
    async def _open_stream(self, url: str, payload: dict[str, Any]) -> AsyncIterator[str]:
        """POST and yield response lines, mapping errors like ``_request``."""
        self._require_configured()
        try:
            async with self.client().stream("POST", url, json=payload) as response:
                if response.status_code >= 400:
                    await response.aread()
                    self._raise_for_response(response)
                async for line in response.aiter_lines():
                    yield line
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, ErrorKind.TIMEOUT, "stream timed out") from exc
        except httpx.TransportError as exc:
            raise ProviderError(
                self.name, ErrorKind.CONNECTION, f"stream connection failed: {self._clean(str(exc), 200)}"
            ) from exc

    async def _sse_json(self, url: str, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """Parse a Server-Sent-Events stream whose ``data:`` lines carry JSON."""
        async for line in self._open_stream(url, payload):
            line = line.strip()
            if not line or line.startswith(":") or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                yield json.loads(data)
            except ValueError as exc:
                raise ProviderError(self.name, ErrorKind.INVALID_RESPONSE, "malformed stream chunk") from exc

    def _json(self, response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(self.name, ErrorKind.INVALID_RESPONSE, "response was not valid JSON") from exc
        if not isinstance(data, dict):
            raise ProviderError(self.name, ErrorKind.INVALID_RESPONSE, "unexpected response shape")
        return data

    def _ensure_text(self, text: str, finish_reason: str | None) -> None:
        if not text.strip():
            raise ProviderError(
                self.name, ErrorKind.INVALID_RESPONSE, f"provider returned an empty response (finish_reason={finish_reason})"
            )
