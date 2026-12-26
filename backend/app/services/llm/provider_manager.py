"""The single entry point for all AI calls.

Generation/modification services talk ONLY to ``ProviderManager``; they never
call a provider directly. The manager is responsible for:

* ordering providers by configurable priority, honouring a user's selection;
* local-only routing for sensitive work (no external provider is contacted);
* application-level daily request budgets that protect free quotas;
* bounded retries with exponential backoff + jitter (never infinite);
* rate-limit detection, honouring Retry-After, and per-provider cooldowns;
* falling through to the next provider (if fallback is allowed);
* recording every request actually sent (success or failure) for usage tracking;
* structured JSON output with schema validation and a bounded repair loop;
* streaming, with fallback allowed only before the first token is emitted.

It never reports success unless a provider returned a usable response.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Generic, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.core.exceptions import (
    AIResponseError,
    AIUnavailableError,
    ModelNotAvailableError,
    ProviderNotAvailableError,
)
from app.services.llm.base_provider import (
    RETRYABLE_KINDS,
    BaseProvider,
    ChatMessage,
    CompletionRequest,
    CompletionResult,
    ErrorKind,
    ModelInfo,
    ProviderError,
    ProviderHealth,
    TokenUsage,
)
from app.services.llm.browser_provider import BrowserProvider, current_ai_user
from app.services.llm.gemini_provider import GeminiProvider
from app.services.llm.groq_provider import GroqProvider
from app.services.llm.json_utils import extract_json
from app.services.llm.model_registry import ModelRegistry
from app.services.llm.localai_provider import LocalAIProvider
from app.services.llm.nvidia_provider import NvidiaProvider
from app.services.llm.ollama_provider import OllamaProvider
from app.services.llm.openrouter_provider import OpenRouterProvider
from app.services.llm.together_provider import TogetherProvider
from app.services.llm.usage_tracker import UsageTracker

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

RETRY, NEXT_MODEL, NEXT_PROVIDER = "retry", "next_model", "next_provider"
PAID_PASS = "(paid models allowed by the owner)"  # tried only after every free candidate

PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
    "gemini": GeminiProvider,
    "groq": GroqProvider,
    "nvidia": NvidiaProvider,
    "together": TogetherProvider,
    "ollama": OllamaProvider,
    "localai": LocalAIProvider,
    "openrouter": OpenRouterProvider,
    "browser": BrowserProvider,
}


# A pause of at least this long is saved to disk (restarts keep it).
LONG_COOLDOWN_SECONDS = 600
# Failures that say "this service is in trouble right now" (as opposed to a bad request for one model).
SERVICE_TROUBLE_KINDS = {ErrorKind.RATE_LIMITED, ErrorKind.QUOTA_EXHAUSTED, ErrorKind.TIMEOUT, ErrorKind.SERVER,
                         ErrorKind.MODEL_NOT_FOUND}
FAILURE_WINDOW_SECONDS = 120.0
# "The request is too big for this service": a smaller request works, so this does not count as the service failing.
TOO_LARGE_WORDS = ("too large", "too long", "context length", "context_length", "maximum context", "reduce the length",
                   "too many tokens")

# One time limit for a whole job (e.g. a change request), shared by every AI call it makes: (end, limit seconds).
# Set by the job itself, so it is local to that job's task and never counts time spent waiting in the queue.
_job_deadline: ContextVar[tuple[float, float] | None] = ContextVar("ai_job_deadline", default=None)


def start_job_deadline(seconds: float):  # noqa: ANN201 - returns the token for end_job_deadline
    return _job_deadline.set((time.monotonic() + seconds, seconds) if seconds > 0 else None)


def end_job_deadline(token) -> None:  # noqa: ANN001
    _job_deadline.reset(token)


def job_time_left() -> float | None:
    """Seconds left for the current job; None when it has no limit."""
    deadline = _job_deadline.get()
    return None if deadline is None else deadline[0] - time.monotonic()


def job_out_of_time() -> bool:
    left = job_time_left()
    return left is not None and left <= 0


@dataclass(frozen=True)
class AIContext:
    """Who is asking, why, and under which routing constraints."""

    user_id: int | None = None
    project_id: int | None = None
    purpose: str = "general"
    provider: str | None = None  # preferred provider (tried first)
    model: str | None = None  # preferred model on that provider
    local_only: bool = False  # True => only local providers (e.g. private code without consent)
    allow_fallback: bool | None = None  # None => settings.ai_allow_fallback
    prefer_paid: bool = False  # writing code: the owner's allowed paid models first, free models as fallback


@dataclass
class StructuredResult(Generic[T]):
    data: T
    result: CompletionResult
    attempts: int


@dataclass
class _Attempt:
    provider: str
    model: str | None
    error_kind: str
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "error_kind": self.error_kind, "message": self.message}


class ProviderManager:
    def __init__(
        self,
        settings: Settings,
        providers: dict[str, BaseProvider],
        usage: UsageTracker | None = None,
        *,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self.providers = providers
        self.usage = usage
        self.registry = ModelRegistry(providers, settings.ai_model_cache_ttl_seconds, clock,
                                      preferred=settings.ai_preferred_model_patterns)
        self._sleep = sleep
        self._clock = clock
        self._cooldown_until: dict[str, float] = {}
        self._cooldown_reason: dict[str, str] = {}
        self._health_cache: dict[str, tuple[float, ProviderHealth]] = {}
        self._recent_failures: dict[str, list[tuple[float, str | None]]] = {}  # provider -> (when, model)
        self._failures_in_a_row: dict[str, int] = {}  # provider -> failed calls since its last success
        # Long pauses (a model's daily quota is used up, ...) are saved, so a restart does not rediscover them by
        # spending more failing requests.
        self._cooldown_file = settings.data_dir / "ai_cooldowns.json" if settings.ai_remember_cooldowns else None
        self._load_cooldowns()

    # ---- provider bookkeeping ------------------------------------------------------
    @property
    def priority(self) -> list[str]:
        """Providers eligible for automatic routing, in priority order."""
        return [name for name in self.settings.ai_provider_priority if name in self.providers]

    def all_provider_names(self) -> list[str]:
        ordered = self.priority
        return ordered + [name for name in self.providers if name not in ordered]

    def get(self, name: str) -> BaseProvider:
        provider = self.providers.get(name)
        if provider is None:
            raise ProviderNotAvailableError(f"Unknown provider '{name}'", details={"known": list(self.providers)})
        return provider

    # Cooldown keys are either "<provider>" (whole provider) or "<provider>::<model>".
    @staticmethod
    def _model_key(name: str, model: str) -> str:
        return f"{name}::{model}"

    def _remaining(self, key: str) -> float:
        return max(0.0, self._cooldown_until.get(key, 0.0) - self._clock())

    def cooldown_remaining(self, name: str, model: str | None = None) -> float:
        """Provider-wide cooldown, or (if model given) the larger of provider and model cooldown."""
        remaining = self._remaining(name)
        if model is not None:
            remaining = max(remaining, self._remaining(self._model_key(name, model)))
        return remaining

    def models_cooling_down(self, name: str) -> dict[str, float]:
        prefix = f"{name}::"
        return {
            key[len(prefix):]: round(self._remaining(key), 1)
            for key in self._cooldown_until
            if key.startswith(prefix) and self._remaining(key) > 0
        }

    def _is_local(self, name: str) -> bool:
        provider = self.providers.get(name)
        return bool(provider is not None and provider.is_local)

    def _set_cooldown(self, key: str, seconds: float, reason: str) -> None:
        # AI on the person's own computer is never set aside: it is often the only AI they allow, so setting it
        # aside would make "Try again" fail at once without asking it. Its problems (not running, slow, tab in the
        # background) are fixed on their side, after which the next try should go straight to it.
        if self._is_local(key.split("::", 1)[0]):
            return
        until = self._clock() + max(1.0, seconds)
        if until > self._cooldown_until.get(key, 0.0):
            self._cooldown_until[key] = until
            self._cooldown_reason[key] = reason
            logger.warning("%s cooling down for %.0fs: %s", key, seconds, reason)
            if seconds >= LONG_COOLDOWN_SECONDS:
                self._save_cooldowns()

    def _load_cooldowns(self) -> None:
        if self._cooldown_file is None or not self._cooldown_file.is_file():
            return
        try:
            saved = json.loads(self._cooldown_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        now_wall, now = time.time(), self._clock()
        for key, item in (saved if isinstance(saved, dict) else {}).items():
            try:
                left = float(item["until"]) - now_wall
            except (KeyError, TypeError, ValueError):
                continue
            if left > 0:
                self._cooldown_until[key] = now + left
                self._cooldown_reason[key] = str(item.get("reason", ""))[:200]

    def _save_cooldowns(self) -> None:
        if self._cooldown_file is None:
            return
        now_wall, now = time.time(), self._clock()
        data = {key: {"until": now_wall + (until - now), "reason": self._cooldown_reason.get(key, "")}
                for key, until in self._cooldown_until.items() if until - now >= LONG_COOLDOWN_SECONDS}
        try:
            self._cooldown_file.parent.mkdir(parents=True, exist_ok=True)
            self._cooldown_file.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            logger.warning("Could not save the AI cooldowns")

    def _note_failure(self, name: str, model: str | None, error: ProviderError) -> None:
        """Several models of one service failing one after another (quota, rate limit, overload, timeout): skip the
        whole service for a while instead of trying its next model on every request."""
        if error.kind == ErrorKind.AUTH and error.status_code == 401:  # a wrong or expired key won't fix itself soon
            self._set_cooldown(name, self.settings.ai_quota_cooldown_seconds, f"refused our key: {error.message[:120]}")
            return
        too_large = error.kind == ErrorKind.BAD_REQUEST and any(w in error.message.lower() for w in TOO_LARGE_WORDS)
        if error.kind not in (ErrorKind.NOT_CONFIGURED, ErrorKind.BUDGET_EXCEEDED) and not too_large:
            streak = self._failures_in_a_row.get(name, 0) + 1
            self._failures_in_a_row[name] = streak
            if streak >= self.settings.ai_provider_failures_in_a_row_before_pause:
                self._failures_in_a_row[name] = 0
                self._set_cooldown(name, self.settings.ai_provider_pause_seconds,
                                   f"failed {streak} times in a row; last: {error.message[:120]}")
                return
        if error.kind not in SERVICE_TROUBLE_KINDS:
            return
        now = self._clock()
        window = [(t, m) for t, m in self._recent_failures.get(name, []) if now - t < FAILURE_WINDOW_SECONDS]
        window.append((now, model))
        self._recent_failures[name] = window
        if len({m for _, m in window}) >= self.settings.ai_provider_failures_before_pause:
            self._recent_failures[name] = []
            self._set_cooldown(name, self.settings.ai_provider_pause_seconds,
                               f"{len(window)} models failed in a row; last: {error.message[:120]}")

    async def reset_provider(self, name: str) -> None:
        """Forget what is known about a provider (its address changed): models, health, cooldowns, connection."""
        self.registry.invalidate(name)
        self._health_cache.pop(name, None)
        self.clear_cooldown(name)
        await self.providers[name].aclose()

    def clear_cooldown(self, name: str) -> None:
        self._failures_in_a_row.pop(name, None)
        self._recent_failures.pop(name, None)
        for key in [k for k in self._cooldown_until if k == name or k.startswith(f"{name}::")]:
            self._cooldown_until.pop(key, None)
            self._cooldown_reason.pop(key, None)

    def daily_budget(self, name: str) -> int:
        return int(self.settings.ai_provider_daily_request_budget.get(name, 0))

    async def _used_today(self, name: str) -> int | None:
        if self.usage is None:
            return None
        return await asyncio.to_thread(self.usage.provider_requests_today, name)

    async def _budget_exceeded(self, name: str) -> bool:
        budget = self.daily_budget(name)
        if budget <= 0:
            return False
        used = await self._used_today(name)
        return used is not None and used >= budget

    # ---- discovery & health ---------------------------------------------------------
    def provider_info(self) -> list[dict[str, Any]]:
        priority = self.priority
        return [
            {
                "name": name,
                "display_name": p.display_name,
                "is_local": p.is_local,
                "enabled": p.enabled,
                "configured": p.is_configured(),
                "priority": priority.index(name) + 1 if name in priority else None,
                "default_model": p.configured_default_model() or None,
                "cost_note": p.cost_note,
                "daily_request_budget": self.daily_budget(name) or None,
            }
            for name, p in ((n, self.providers[n]) for n in self.all_provider_names())
        ]

    async def _health(self, name: str, refresh: bool) -> ProviderHealth:
        cached = self._health_cache.get(name)
        if not refresh and cached and self._clock() - cached[0] < self.settings.ai_status_cache_ttl_seconds:
            return cached[1]
        health = await self.providers[name].check_health()
        self._health_cache[name] = (self._clock(), health)
        return health

    async def status(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        names = self.all_provider_names()
        healths = await asyncio.gather(*(self._health(n, refresh) for n in names))
        info_by_name = {i["name"]: i for i in self.provider_info()}
        result = []
        for name, health in zip(names, healths, strict=True):
            used = await self._used_today(name)
            budget = self.daily_budget(name)
            cooldown = self.cooldown_remaining(name)
            budget_ok = budget <= 0 or used is None or used < budget
            available = health.configured and health.reachable and health.error is None and cooldown == 0 and budget_ok
            result.append(
                {
                    **info_by_name[name],
                    "configured": health.configured,
                    "reachable": health.reachable,
                    "available": available,
                    "latency_ms": health.latency_ms,
                    "error": health.error,
                    "error_kind": health.error_kind,
                    "details": health.details,
                    "checked_at": health.checked_at,
                    "cooldown_seconds": round(cooldown, 1),
                    "cooldown_reason": self._cooldown_reason.get(name) if cooldown else None,
                    "models_cooling_down": self.models_cooling_down(name),
                    "requests_today": used,
                    "budget_exhausted": not budget_ok,
                }
            )
        return result

    async def list_models(self, provider: str | None = None, *, refresh: bool = False) -> list[dict[str, Any]]:
        names = [provider] if provider else self.all_provider_names()
        for name in names:
            self.get(name)

        async def one(name: str) -> dict[str, Any]:
            p = self.providers[name]
            if not p.enabled or not p.is_configured():
                return {"provider": name, "models": [], "error": "provider not configured", "default_model": None}
            try:
                models = await self.registry.get_models(name, refresh=refresh)
                default = await self.registry.resolve_model(name) if models else None
            except ProviderError as exc:
                return {"provider": name, "models": [], "error": exc.message, "default_model": None}
            return {"provider": name, "models": models, "error": None, "default_model": default}

        return list(await asyncio.gather(*(one(n) for n in names)))

    async def validate_selection(self, provider: str, model: str) -> ModelInfo:
        p = self.get(provider)
        if not p.enabled or not p.is_configured():
            raise ProviderNotAvailableError(f"Provider '{provider}' is not configured")
        try:
            models = await self.registry.get_models(provider, refresh=True)
        except ProviderError as exc:
            raise ProviderNotAvailableError(
                f"Cannot list models for '{provider}': {exc.message}", details={"error_kind": exc.kind}
            ) from exc
        for info in models:
            if info.id == model:
                return info
        raise ModelNotAvailableError(
            f"Model '{model}' is not an available free model on '{provider}'",
            details={"provider": provider, "model": model},
        )

    # ---- routing --------------------------------------------------------------------
    async def _candidates(self, ctx: AIContext) -> tuple[list[tuple[str, str | None]], list[_Attempt]]:
        allow_fallback = self.settings.ai_allow_fallback if ctx.allow_fallback is None else ctx.allow_fallback
        order: list[str] = []
        if ctx.provider:
            self.get(ctx.provider)
            order.append(ctx.provider)
        if not ctx.provider or allow_fallback:
            order += [n for n in self.priority if n not in order]
            if ctx.local_only:  # on-device work: every AI on this computer is a candidate, listed or not
                order += [n for n, p in self.providers.items() if p.is_local and n not in order]

        candidates: list[tuple[str, str | None]] = []
        skipped: list[_Attempt] = []
        for name in order:
            provider = self.providers[name]
            model = ctx.model if name == ctx.provider else None
            if ctx.local_only and not provider.is_local:
                skipped.append(_Attempt(name, model, "local_only", "skipped: request is restricted to local providers"))
            elif not provider.enabled or not provider.is_configured():
                skipped.append(_Attempt(name, model, ErrorKind.NOT_CONFIGURED, "skipped: not configured"))
            elif (remaining := self.cooldown_remaining(name)) > 0:
                skipped.append(
                    _Attempt(name, model, "cooldown", f"skipped: cooling down for {remaining:.0f}s ({self._cooldown_reason.get(name)})")
                )
            elif await self._budget_exceeded(name):
                skipped.append(_Attempt(name, model, ErrorKind.BUDGET_EXCEEDED, "skipped: daily application budget reached"))
            else:
                candidates.append((name, model))
        # Paid models the owner allowed by name come last, after every free model of every service; except for
        # writing code (when the owner turned that on and nobody picked an AI), where they come first.
        paid = [(name, PAID_PASS) for name, model in list(candidates)
                if model is None and self.providers[name].allows_paid_models()]
        if ctx.prefer_paid and not ctx.provider and self.settings.ai_paid_first_for_code:
            return paid + candidates, skipped
        return candidates + paid, skipped

    def _backoff(self, attempt: int) -> float:
        base = min(self.settings.ai_backoff_max_seconds, self.settings.ai_backoff_base_seconds * (2**attempt))
        return base * (0.5 + random.random() / 2)

    def _on_error(self, name: str, model: str | None, error: ProviderError, attempt: int) -> tuple[str, float]:
        """Decide what to do after a failed call.

        Returns (action, delay) where action is one of:
        ``retry`` (same model, after ``delay`` seconds), ``next_model`` (another
        free model of the same provider) or ``next_provider``.

        Rate limits/quotas are cooled down per model when the provider's limits
        are per model (Gemini, Groq), otherwise for the whole provider.
        """
        self._note_failure(name, model, error)
        has_retries_left = attempt < self.settings.ai_max_retries
        kind = error.kind
        per_model = model is not None and self.providers[name].rate_limits_per_model
        scope_key = self._model_key(name, model) if per_model else name
        move_on = NEXT_MODEL if per_model else NEXT_PROVIDER
        if kind == ErrorKind.RATE_LIMITED:
            wait = error.retry_after
            if wait is not None and wait > self.settings.ai_max_retry_after_wait_seconds:
                self._set_cooldown(scope_key, wait, "rate limited")
                return move_on, 0.0
            if not has_retries_left:
                self._set_cooldown(scope_key, wait or self.settings.ai_rate_limit_cooldown_seconds, "rate limited")
                return move_on, 0.0
            return RETRY, max(0.5, wait) if wait is not None else self._backoff(attempt)
        if kind == ErrorKind.QUOTA_EXHAUSTED:
            self._set_cooldown(
                scope_key, max(error.retry_after or 0.0, self.settings.ai_quota_cooldown_seconds), "quota exhausted"
            )
            return move_on, 0.0
        if kind == ErrorKind.MODEL_NOT_FOUND:
            # Providers sometimes still list models they refuse to serve (e.g. Gemini:
            # "no longer available to new users"); park it so it isn't retried.
            if model is not None:
                self._set_cooldown(self._model_key(name, model), self.settings.ai_quota_cooldown_seconds, "model not available")
            self.registry.invalidate(name)
            return NEXT_MODEL, 0.0
        # An overloaded (503) or hanging model rarely recovers within seconds:
        # waiting on it again wastes the user's time, so switch model instead, and
        # park it briefly so the next requests (e.g. the next generated file) don't
        # spend a free-tier request rediscovering the same overload.
        if kind == ErrorKind.TIMEOUT or (kind == ErrorKind.SERVER and error.status_code == 503):
            if model is not None:  # a model that hangs costs every request the full timeout: park it longer
                self._set_cooldown(
                    self._model_key(name, model),
                    self.settings.ai_timeout_cooldown_seconds if kind == ErrorKind.TIMEOUT
                    else self.settings.ai_overload_cooldown_seconds,
                    "timed out" if kind == ErrorKind.TIMEOUT else "overloaded",
                )
            return NEXT_MODEL, 0.0
        if kind == ErrorKind.BAD_REQUEST:
            return NEXT_MODEL, 0.0  # often model-specific (e.g. unsupported parameter)
        if kind in RETRYABLE_KINDS:
            if has_retries_left:
                return RETRY, self._backoff(attempt)
            return (NEXT_PROVIDER if kind == ErrorKind.CONNECTION else NEXT_MODEL), 0.0
        return NEXT_PROVIDER, 0.0  # auth, not configured, ...

    async def _models_to_try(self, name: str, wanted: str | None) -> list[str]:
        """The resolved model first; if the caller did not pin a model, a few
        alternative free models of the same provider as fallbacks."""
        if wanted == PAID_PASS:
            paid = [m.id for m in await self.registry.get_models(name) if not m.is_free]
            usable = [m for m in paid if self.cooldown_remaining(name, m) == 0]
            if not usable:
                raise ProviderError(name, ErrorKind.MODEL_NOT_FOUND, "no allowed paid model is usable right now")
            return usable[: self.settings.ai_max_models_per_provider]
        first = await self._resolve(name, wanted)
        if wanted:  # picked by name (in Settings): used as chosen
            if (remaining := self.cooldown_remaining(name, first)) > 0:
                raise ProviderError(
                    name, ErrorKind.RATE_LIMITED, f"model {first} is cooling down for {remaining:.0f}s",
                    retry_after=remaining,
                )
            return [first]
        free = [m.id for m in await self.registry.get_models(name) if m.is_free]
        if not free:
            raise ProviderError(name, ErrorKind.MODEL_NOT_FOUND, "no free models right now")
        ordered = ([first] if first in free else []) + [m for m in free if m != first]
        usable = [m for m in ordered if self.cooldown_remaining(name, m) == 0]
        if not usable:
            raise ProviderError(name, ErrorKind.RATE_LIMITED, "all free models of this provider are cooling down")
        return usable[: self.settings.ai_max_models_per_provider]

    async def _record(
        self,
        ctx: AIContext,
        provider: str,
        model: str,
        *,
        usage: TokenUsage | None = None,
        latency_ms: int | None = None,
        error: ProviderError | None = None,
    ) -> None:
        if self.usage is None:
            return
        if error is None:
            status = "success"
        elif error.kind in (ErrorKind.RATE_LIMITED, ErrorKind.QUOTA_EXHAUSTED):
            status = "rate_limited"
        else:
            status = "error"
        await asyncio.to_thread(
            self.usage.record,
            provider=provider,
            model=model,
            status=status,
            user_id=ctx.user_id,
            project_id=ctx.project_id,
            purpose=ctx.purpose,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            latency_ms=latency_ms,
            error_kind=str(error.kind) if error else None,
            error_message=(f"HTTP {error.status_code}: {error.message}" if error and error.status_code
                           else error.message if error else None),
        )

    async def _resolve(self, name: str, model: str | None) -> str:
        try:
            return await self.registry.resolve_model(name, model)
        except ProviderError:
            raise
        except ModelNotAvailableError as exc:
            raise ProviderError(name, ErrorKind.MODEL_NOT_FOUND, exc.message) from exc

    def _unavailable(self, attempts: list[_Attempt], skipped: list[_Attempt], *,
                     gave_up_after: float | None = None, job_limit: float | None = None) -> AIUnavailableError:
        if job_limit is not None:
            span = f"{job_limit / 60:g}-minute" if job_limit >= 60 else f"{job_limit:g}-second"
            message = (f"This took longer than the {span} limit, so it was stopped "
                       "(the AI services are slow, busy or out of free requests). Please try again in a few minutes.")
        elif gave_up_after is not None:
            message = (f"The AI services did not give a usable answer within {gave_up_after:.0f} seconds "
                       "(they are busy or out of free requests). Please try again in a few minutes.")
        elif not attempts and not skipped:
            message = "No AI provider is configured"
        elif not attempts:
            message = "No AI provider is currently usable"
        else:
            message = "All AI providers failed for this request"
        local = bool(attempts) and all(self._is_local(a.provider) for a in attempts)
        return AIUnavailableError(
            message,
            details={
                **({"reason": "time_limit"} if job_limit is not None else {}),
                **({"local": True} if local else {}),  # only the AI on the person's computer was asked
                "attempts": [a.as_dict() for a in attempts],
                "skipped": [s.as_dict() for s in skipped],
                "hint": "The AI services are busy or out of free requests right now. Try again in a few minutes; "
                        "Settings → AI assistant shows which services are working.",
            },
        )

    # ---- completion -----------------------------------------------------------------
    async def complete(self, request: CompletionRequest, ctx: AIContext | None = None) -> CompletionResult:
        ctx = ctx or AIContext()
        candidates, skipped = await self._candidates(ctx)
        attempts: list[_Attempt] = []
        began = time.monotonic()
        deadline = self.settings.ai_request_deadline_seconds

        def out_of_time() -> bool:  # one request may still run long; no NEW try starts after the time limit
            return bool(attempts) and deadline > 0 and time.monotonic() - began > deadline

        def time_up() -> AIUnavailableError:  # the whole job's limit (all its AI calls together) is reached
            logger.warning("AI request (%s) stopped: the job's time limit is reached", ctx.purpose)
            limit = _job_deadline.get()
            return self._unavailable(attempts, skipped, job_limit=limit[1] if limit else None)

        if job_out_of_time():
            raise time_up()
        for name, wanted_model in candidates:
            if job_out_of_time():
                raise time_up()
            if out_of_time():
                logger.warning("AI request (%s) given up after %.0fs and %d failed tries", ctx.purpose,
                               time.monotonic() - began, len(attempts))
                raise self._unavailable(attempts, skipped, gave_up_after=time.monotonic() - began)
            provider = self.providers[name]
            try:
                models = await self._models_to_try(name, wanted_model)
            except ProviderError as exc:
                attempts.append(_Attempt(name, wanted_model, exc.kind, exc.message))
                continue
            action = NEXT_MODEL
            for model in models:
                for attempt in range(self.settings.ai_max_retries + 1):
                    if out_of_time():
                        action = NEXT_PROVIDER
                        break
                    if self.cooldown_remaining(name) > 0:
                        action = NEXT_PROVIDER
                        break
                    if self.cooldown_remaining(name, model) > 0:
                        action = NEXT_MODEL
                        break
                    if job_out_of_time():
                        raise time_up()
                    started = time.perf_counter()
                    user_token = current_ai_user.set(ctx.user_id)
                    left = job_time_left()
                    try:
                        call = provider.complete(request, model)
                        result = await (call if left is None else asyncio.wait_for(call, left))
                    except TimeoutError:  # the job's limit ran out during this call: stop it, don't wait it out
                        current_ai_user.reset(user_token)
                        latency = int((time.perf_counter() - started) * 1000)
                        stopped = ProviderError(name, ErrorKind.TIMEOUT, "stopped: the time limit was reached")
                        await self._record(ctx, name, model, latency_ms=latency, error=stopped)
                        attempts.append(_Attempt(name, model, stopped.kind, stopped.message))
                        raise time_up() from None
                    except ProviderError as exc:
                        current_ai_user.reset(user_token)
                        latency = int((time.perf_counter() - started) * 1000)
                        await self._record(ctx, name, model, latency_ms=latency, error=exc)
                        attempts.append(_Attempt(name, model, exc.kind, exc.message))
                        action, delay = self._on_error(name, model, exc, attempt)
                        if action != RETRY:
                            break
                        left = job_time_left()
                        await self._sleep(delay if left is None else max(0.0, min(delay, left)))
                        continue
                    current_ai_user.reset(user_token)
                    self._failures_in_a_row.pop(name, None)
                    await self._record(ctx, name, model, usage=result.usage, latency_ms=result.latency_ms)
                    return result
                if action == NEXT_PROVIDER:
                    break
        raise self._unavailable(attempts, skipped)

    async def complete_json(
        self, request: CompletionRequest, schema: type[T], ctx: AIContext | None = None
    ) -> StructuredResult[T]:
        """Ask for JSON matching ``schema``; validate it; repair a bounded number of times.

        Repairs go to the model that wrote the answer. If it still cannot produce valid JSON (and nobody picked
        that model), it is set aside for a while and the request is tried once more on the next AI service."""
        original = ctx or AIContext()
        instruction = (
            "Respond ONLY with one JSON object, without markdown fences or commentary. "
            "It must validate against this JSON Schema:\n" + json.dumps(schema.model_json_schema())
        )
        last_error = ""
        result: CompletionResult | None = None
        total = 0
        rounds = 1 if original.provider else 2
        for round_number in range(rounds):
            ctx = original
            messages = [ChatMessage(role="system", content=instruction), *request.messages]
            limit = request.max_output_tokens
            for attempt in range(self.settings.ai_json_repair_attempts + 1):
                current = request.model_copy(update={"messages": messages, "json_mode": True,
                                                     "max_output_tokens": limit})
                result = await self.complete(current, ctx)
                total += 1
                try:
                    data = schema.model_validate(extract_json(result.text))
                    return StructuredResult(data=data, result=result, attempts=total)
                except (ValueError, ValidationError) as exc:
                    last_error = str(exc)[:1500]
                    logger.info("Structured output invalid from %s/%s: %s", result.provider, result.model,
                                last_error[:200])
                    cut_off = result.finish_reason in ("length", "max_tokens", "MAX_TOKENS")
                    if cut_off and limit:  # the JSON was simply too long for the limit: give it more room
                        limit = min(limit * 2, 32_768)
                    messages = [
                        *messages,
                        ChatMessage(role="assistant", content=result.text[:8000]),
                        ChatMessage(
                            role="user",
                            content=("Your previous answer was cut off before the JSON ended. Return the COMPLETE "
                                     "JSON object, shorter if needed (fewer words in text fields)." if cut_off else
                                     f"Your previous answer was not valid for the schema: {last_error}\n"
                                     "Return ONLY the corrected JSON object."),
                        ),
                    ]
                    # Repair with the same provider/model that produced the answer.
                    ctx = replace(original, provider=result.provider, model=result.model)
            if round_number + 1 < rounds and result is not None:
                self._set_cooldown(self._model_key(result.provider, result.model),
                                   self.settings.ai_overload_cooldown_seconds * 5, "gave invalid structured output")
                logger.warning("%s/%s could not produce valid JSON for %s; trying another AI service",
                               result.provider, result.model, original.purpose)
        raise AIResponseError(
            "The AI model did not return valid structured output",
            details={
                "provider": result.provider if result else None,
                "model": result.model if result else None,
                "validation_error": last_error,
            },
        )

    # ---- streaming --------------------------------------------------------------------
    async def stream(self, request: CompletionRequest, ctx: AIContext | None = None) -> AsyncIterator[dict[str, Any]]:
        """Yield events: ``start`` → ``delta``* → ``end``, or a final ``error``.

        Falls back to another provider only if nothing has been emitted yet.
        """
        ctx = ctx or AIContext()
        candidates, skipped = await self._candidates(ctx)
        attempts: list[_Attempt] = []
        for name, wanted_model in candidates:
            provider = self.providers[name]
            try:
                models = await self._models_to_try(name, wanted_model)
            except ProviderError as exc:
                attempts.append(_Attempt(name, wanted_model, exc.kind, exc.message))
                continue
            action = NEXT_MODEL
            for model in models:
                for attempt in range(self.settings.ai_max_retries + 1):
                    if self.cooldown_remaining(name) > 0:
                        action = NEXT_PROVIDER
                        break
                    if self.cooldown_remaining(name, model) > 0:
                        action = NEXT_MODEL
                        break
                    started = time.perf_counter()
                    emitted = False
                    parts: list[str] = []
                    usage: TokenUsage | None = None
                    finish: str | None = None
                    current_ai_user.set(ctx.user_id)
                    try:
                        async for chunk in provider.stream(request, model):
                            if chunk.text:
                                if not emitted:
                                    emitted = True
                                    yield {"type": "start", "provider": name, "model": model}
                                parts.append(chunk.text)
                                yield {"type": "delta", "text": chunk.text}
                            usage = chunk.usage or usage
                            finish = chunk.finish_reason or finish
                        if not "".join(parts).strip():
                            raise ProviderError(
                                name, ErrorKind.INVALID_RESPONSE, f"empty stream (finish_reason={finish})"
                            )
                    except ProviderError as exc:
                        latency = int((time.perf_counter() - started) * 1000)
                        await self._record(ctx, name, model, latency_ms=latency, error=exc)
                        attempts.append(_Attempt(name, model, exc.kind, exc.message))
                        if emitted:
                            yield {"type": "error", "code": "stream_interrupted", "message": str(exc), "partial": True}
                            return
                        action, delay = self._on_error(name, model, exc, attempt)
                        if action != RETRY:
                            break
                        await self._sleep(delay)
                        continue
                    latency = int((time.perf_counter() - started) * 1000)
                    self._failures_in_a_row.pop(name, None)
                    await self._record(ctx, name, model, usage=usage, latency_ms=latency)
                    yield {
                        "type": "end",
                        "provider": name,
                        "model": model,
                        "finish_reason": finish,
                        "usage": (usage or TokenUsage()).model_dump(),
                        "latency_ms": latency,
                    }
                    return
                if action == NEXT_PROVIDER:
                    break
        error = self._unavailable(attempts, skipped)
        yield {"type": "error", "code": error.code, "message": error.message, "details": error.details}

    async def aclose(self) -> None:
        await asyncio.gather(*(p.aclose() for p in self.providers.values()), return_exceptions=True)


def build_provider_manager(
    settings: Settings,
    usage: UsageTracker | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ProviderManager:
    providers = {name: cls(settings, transport=transport) for name, cls in PROVIDER_CLASSES.items()}
    return ProviderManager(settings, providers, usage)
