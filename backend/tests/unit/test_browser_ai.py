"""AI on the user's computer, through their open browser tab (for when the app runs on a server).

Real: the relay, the provider, routing and the API. The "browser" is played by the test.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import AIUnavailableError
from app.main import create_app
from app.services.llm.base_provider import ChatMessage, CompletionRequest
from app.services.llm.browser_relay import BrowserRelay
from app.services.llm.provider_manager import AIContext
from tests.conftest import build_manager, make_settings, register_and_login

REQ = CompletionRequest(messages=[ChatMessage(role="user", content="write hello.py")], max_output_tokens=64, json_mode=True)


async def _browser(relay: BrowserRelay, user_id: int, reply: dict) -> dict:
    job = None
    for _ in range(10):
        job = await relay.next(user_id, 1.0)
        if job:
            break
    assert job, "the request never reached the browser"
    assert relay.answer(user_id, job["id"], reply)
    return job


@pytest.mark.anyio
async def test_the_users_browser_answers_with_their_local_ai(tmp_path, db, fake_ai):
    manager = build_manager(make_settings(tmp_path, browser_ai_enabled=True, ollama_enabled=False), db, fake_ai)
    relay = manager.providers["browser"].relay
    waiting = asyncio.create_task(relay.next(7, 0.2))  # the tab is open
    await asyncio.sleep(0)
    await waiting
    browser = asyncio.create_task(_browser(relay, 7, {"text": "print('hello')", "output_tokens": 5}))
    result = await manager.complete(REQ, AIContext(user_id=7, local_only=True))
    job = await asyncio.wait_for(browser, 5)
    assert (result.provider, result.text, result.usage.output_tokens) == ("browser", "print('hello')", 5)
    assert job["messages"] == [{"role": "user", "content": "write hello.py"}] and job["json"] is True
    assert fake_ai.requests == []  # no online service was asked


@pytest.mark.anyio
async def test_without_an_open_tab_it_says_so_instead_of_waiting(tmp_path, db, fake_ai):
    manager = build_manager(make_settings(tmp_path, browser_ai_enabled=True, ollama_enabled=False,
                                          browser_ai_reconnect_seconds=0.3), db, fake_ai)
    with pytest.raises(AIUnavailableError) as caught:
        await asyncio.wait_for(manager.complete(REQ, AIContext(user_id=7, local_only=True)), 5)
    assert "your computer is not connected" in str(caught.value.details)


@pytest.mark.anyio
async def test_a_request_is_only_given_to_and_answered_by_its_own_user():
    relay = BrowserRelay()
    await relay.next(1, 0)
    await relay.next(2, 0)
    asking = asyncio.create_task(relay.ask(1, {"messages": []}, timeout=5))
    assert await relay.next(2, 0.2) is None  # another user's tab gets nothing
    job = await relay.next(1, 1)
    assert not relay.answer(2, job["id"], {"text": "spoofed"})
    assert relay.answer(1, job["id"], {"text": "real"})
    assert (await asking)["text"] == "real"


@pytest.mark.anyio
async def test_a_closed_tab_fails_the_request_after_a_short_wait():
    now = [0.0]
    relay = BrowserRelay(clock=lambda: now[0])
    relay.check_seconds, relay.reconnect_seconds = 0.02, 120.0
    await relay.next(1, 0)  # seen at t=0
    now[0] = 100.0  # gone
    asking = asyncio.create_task(relay.ask(1, {"messages": []}, timeout=6000))
    await asyncio.sleep(0.1)
    assert not asking.done()  # it may only have lost touch for a moment
    now[0] = 300.0  # gone for longer than the wait
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(asking, 2)


@pytest.mark.anyio
async def test_a_tab_that_loses_touch_for_a_moment_still_gets_the_request():
    """Seen live: a build stopped with "The AI on your computer didn't answer" right after the AI had answered, with
    Ollama running and the tab open: no next request ever reached the AI."""
    now = [0.0]
    relay = BrowserRelay(clock=lambda: now[0])
    relay.check_seconds, relay.reconnect_seconds = 0.02, 120.0
    await relay.next(1, 0, tab="a")
    now[0] = 100.0  # the tab has not asked for 100 seconds
    waiting = asyncio.create_task(relay.wait_connected(1))
    asking = asyncio.create_task(relay.ask(1, {"messages": []}, timeout=6000))
    await asyncio.sleep(0.1)
    now[0] = 150.0
    job = await relay.next(1, 1, tab="a")  # it is back
    assert await waiting is True
    assert relay.answer(1, job["id"], {"text": "done"})
    assert (await asking)["text"] == "done"



@pytest.mark.anyio
async def test_a_request_whose_page_went_away_is_handed_to_the_next_page():
    """Seen live: the page was reloaded while its AI was answering, and the change then waited 30 minutes for an
    answer that would never come. A page keeps asking for work while its AI answers; one that stops is gone."""
    now = [0.0]
    relay = BrowserRelay(clock=lambda: now[0])
    relay.check_seconds = 0.02
    asking = asyncio.create_task(relay.ask(1, {"messages": []}, timeout=600))
    first = await relay.next(1, 1, tab="old")  # the old page takes it...
    now[0] = 100.0  # ...and is reloaded: it never asks again
    again = await relay.next(1, 2, tab="new")
    assert again["id"] == first["id"]  # the reloaded page gets the same request
    assert relay.answer(1, again["id"], {"text": "done"})
    assert (await asking)["text"] == "done"


@pytest.mark.anyio
async def test_a_page_still_working_keeps_its_request():
    now = [0.0]
    relay = BrowserRelay(clock=lambda: now[0])
    relay.check_seconds = 0.02
    asking = asyncio.create_task(relay.ask(1, {"messages": []}, timeout=600))
    first = await relay.next(1, 1, tab="a")
    now[0] = 100.0
    keeps_asking = asyncio.create_task(relay.next(1, 0.5, tab="a"))  # page a is alive, its AI still answering
    assert await relay.next(1, 0.3, tab="b") is None  # so another page is not given the same request
    assert await keeps_asking is None
    assert relay.answer(1, first["id"], {"text": "from a"})
    assert (await asking)["text"] == "from a"

def test_the_relay_api_is_only_there_on_a_server_and_needs_sign_in(tmp_path, fake_ai):
    for enabled, expected in ((False, 404), (True, 204)):
        app = create_app(make_settings(tmp_path / str(enabled), browser_ai_enabled=enabled), ai_transport=fake_ai.transport())
        with TestClient(app) as client:
            assert client.get("/api/ai/relay/next?wait=0").status_code == 401
            headers = register_and_login(client)
            assert client.get("/api/ai/relay/next?wait=0", headers=headers).status_code == expected
            if enabled:
                answer = client.post("/api/ai/relay/unknown", json={"text": "x"}, headers=headers)
                assert answer.status_code == 404


def test_it_is_on_by_default_only_on_a_server(tmp_path):
    assert make_settings(tmp_path, environment="production", jwt_secret_key="p" * 48).browser_ai_active
    assert not make_settings(tmp_path).browser_ai_active
