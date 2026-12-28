from __future__ import annotations

import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Query, Response
from fastapi.responses import StreamingResponse

from app.api.deps import AIDep, CurrentUser, SessionDep, SettingsDep
from app.core.exceptions import BadRequestError, NotFoundError
from app.schemas.ai import (
    AIStatusOut,
    AITestIn,
    AITestOut,
    LocalAIIn,
    LocalAIOut,
    ModelSelectIn,
    ModelsOut,
    ProviderInfoOut,
    RelayAnswerIn,
    SelectionIn,
    SelectionOut,
)
from app.services.llm.base_provider import ChatMessage, CompletionRequest
from app.services.llm import local_settings
from app.services.llm.browser_provider import BrowserProvider
from app.services.llm.json_utils import extract_json
from app.services.llm.selection import context_for_user, get_preference, save_preference

router = APIRouter(prefix="/api/ai", tags=["ai"])


@router.get("/status", response_model=AIStatusOut)
async def ai_status(ai: AIDep, settings: SettingsDep, refresh: bool = Query(False)) -> AIStatusOut:
    """Live connectivity check of each provider (cached for a few seconds unless refresh=true)."""
    providers = await ai.status(refresh=refresh)
    return AIStatusOut(
        any_available=any(p["available"] for p in providers),
        local_available=any(p["available"] and p["is_local"] for p in providers),
        preferred_order=ai.priority,
        allow_fallback=settings.ai_allow_fallback,
        providers=providers,
    )


@router.get("/providers", response_model=list[ProviderInfoOut])
def ai_providers(ai: AIDep) -> list[dict]:
    """Static provider configuration. Never includes credentials."""
    return ai.provider_info()


@router.get("/models", response_model=ModelsOut)
async def ai_models(
    ai: AIDep,
    provider: str | None = Query(None, max_length=32),
    refresh: bool = Query(False),
) -> ModelsOut:
    """Free models discovered from each configured provider."""
    return ModelsOut(providers=await ai.list_models(provider, refresh=refresh))


@router.get("/selection", response_model=SelectionOut)
def get_selection(user: CurrentUser, session: SessionDep) -> SelectionOut:
    pref = get_preference(session, user.id)
    if pref is None:
        return SelectionOut(provider=None, model=None, allow_external_providers=True)
    return SelectionOut(
        provider=pref.provider,
        model=pref.model,
        allow_external_providers=pref.allow_external_providers,
        updated_at=pref.updated_at,
    )


@router.post("/models/select", response_model=SelectionOut)
async def select_model(body: ModelSelectIn, user: CurrentUser, session: SessionDep, ai: AIDep) -> SelectionOut:
    """Validate the model against the provider's live free-model list, then save it for this user."""
    await ai.validate_selection(body.provider, body.model)
    pref = save_preference(
        session,
        user.id,
        provider=body.provider,
        model=body.model,
        allow_external_providers=body.allow_external_providers,
    )
    session.commit()
    return SelectionOut(
        provider=pref.provider,
        model=pref.model,
        allow_external_providers=pref.allow_external_providers,
        updated_at=pref.updated_at,
    )


@router.put("/selection", response_model=SelectionOut)
async def put_selection(body: SelectionIn, user: CurrentUser, session: SessionDep, ai: AIDep) -> SelectionOut:
    """Save the default AI choice: automatic (no provider/model), or a provider and one of its free models,
    plus whether cloud providers may be used at all."""
    if bool(body.provider) != bool(body.model):
        raise BadRequestError("Choose both a provider and a model, or neither for automatic")
    if body.provider:
        if not body.allow_external_providers and not ai.get(body.provider).is_local:
            raise BadRequestError("With 'AI on your computer' chosen, pick an AI that runs on your computer")
        await ai.validate_selection(body.provider, body.model)
    pref = save_preference(session, user.id, provider=body.provider or None, model=body.model or None,
                           allow_external_providers=body.allow_external_providers)
    session.commit()
    return SelectionOut(provider=pref.provider, model=pref.model,
                        allow_external_providers=pref.allow_external_providers, updated_at=pref.updated_at)


@router.get("/local", response_model=LocalAIOut)
def get_local_ai(user: CurrentUser, settings: SettingsDep) -> dict:
    """Where this app looks for an AI on your computer (Ollama, and an OpenAI-compatible server such as LM Studio)."""
    return local_settings.current(settings)


@router.put("/local", response_model=LocalAIOut)
async def put_local_ai(body: LocalAIIn, user: CurrentUser, settings: SettingsDep, ai: AIDep) -> dict:
    """Change those addresses (only on an installation on your own computer; they must be local addresses)."""
    for name in local_settings.update(settings, body.model_dump()):
        await ai.reset_provider(name)
    return local_settings.current(settings)


def _request(body: AITestIn) -> CompletionRequest:
    messages = []
    if body.system:
        messages.append(ChatMessage(role="system", content=body.system))
    prompt = body.prompt
    if body.json_mode and "json" not in prompt.lower():
        prompt += "\n\nRespond in JSON."
    messages.append(ChatMessage(role="user", content=prompt))
    return CompletionRequest(
        messages=messages,
        json_mode=body.json_mode,
        max_output_tokens=body.max_output_tokens,
        temperature=body.temperature,
    )


@router.post("/test", response_model=AITestOut)
async def ai_test(body: AITestIn, user: CurrentUser, session: SessionDep, ai: AIDep) -> AITestOut:
    """Send a real prompt through the provider manager (counts towards usage)."""
    ctx = context_for_user(
        session, user, purpose="ai_test", provider=body.provider, model=body.model, local_only=body.local_only
    )
    result = await ai.complete(_request(body), ctx)
    parsed = None
    if body.json_mode:
        try:
            parsed = extract_json(result.text)
        except ValueError:
            parsed = None
    return AITestOut(**result.model_dump(), parsed_json=parsed)


@router.post("/test/stream")
async def ai_test_stream(body: AITestIn, user: CurrentUser, session: SessionDep, ai: AIDep) -> StreamingResponse:
    """Same as /test but streamed as Server-Sent Events (start, delta..., end | error)."""
    ctx = context_for_user(
        session, user, purpose="ai_test_stream", provider=body.provider, model=body.model, local_only=body.local_only
    )
    request = _request(body)

    async def events() -> AsyncIterator[str]:
        async for event in ai.stream(request, ctx):
            yield f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


def _browser(ai) -> BrowserProvider:  # noqa: ANN001
    provider = ai.providers.get("browser")
    if not isinstance(provider, BrowserProvider) or not provider.enabled:
        raise NotFoundError("AI on your computer through the browser is not used by this copy of the app")
    return provider


@router.get("/relay/next", response_model=None, responses={204: {"description": "Nothing to do yet"}})
async def relay_next(user: CurrentUser, ai: AIDep, wait: float = Query(25.0, ge=0, le=30),
                     tab: str = Query("", max_length=64)) -> Response | dict:
    """For this user's open browser tab: the next AI request to pass to the AI on their computer (waits for one).
    ``tab`` names the page, so a request taken by a page that is then closed or reloaded is handed out again."""
    job = await _browser(ai).relay.next(user.id, wait, tab)
    return job if job is not None else Response(status_code=204)


@router.post("/relay/{request_id}", status_code=204)
def relay_answer(request_id: str, body: RelayAnswerIn, user: CurrentUser, ai: AIDep) -> None:
    """The answer from the AI on the user's computer, for a request given to this same user."""
    if not _browser(ai).relay.answer(user.id, request_id, body.model_dump()):
        raise NotFoundError("This request is no longer waiting for an answer")
