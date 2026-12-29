"""Hands AI requests to the signed-in user's own browser, which passes them to the AI on their computer.

When this app runs on a server on the internet, it cannot reach "localhost" on a visitor's computer, but the
visitor's browser can. So a request for "AI on your computer" waits here until that user's open tab collects it
(``next``), runs it on their local AI (Ollama, LM Studio...) and sends the answer back (``answer``).

A request is only ever given to, and only answered by, the user it belongs to. Everything is in memory: this
works for one server process (Render's free plan runs one).

Each open page has its own ``tab`` id. A page keeps asking for work while its AI answers, so a page that took a
request and stopped asking (reloaded, closed, or frozen by the browser) is gone: the request is handed out again,
to the next page that asks, instead of waiting for an answer that will never come.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# A tab counts as connected while it is waiting for work, or if it asked within this many seconds.
CONNECTED_FOR_SECONDS = 40.0


@dataclass
class _Request:
    user_id: int
    payload: dict[str, Any]
    future: asyncio.Future = field(repr=False)
    taken: bool = False
    taker: str = ""  # the tab that took it
    handed_out: int = 0


class BrowserRelay:
    check_seconds = 5.0  # how often a waiting request checks on its page
    # A page can lose touch for a moment (a dropped connection, a reload, a slow network): a request fails only if no
    # page of this user has asked for work for this long.
    reconnect_seconds = 120.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._queues: dict[int, asyncio.Queue[str]] = defaultdict(asyncio.Queue)
        self._requests: dict[str, _Request] = {}
        self._last_seen: dict[int, float] = {}
        self._waiting: dict[int, int] = defaultdict(int)
        self._tab_seen: dict[tuple[int, str], float] = {}
        self._tab_waiting: dict[tuple[int, str], int] = defaultdict(int)

    def _tab_alive(self, user_id: int, tab: str) -> bool:
        if self._tab_waiting[(user_id, tab)] > 0:
            return True
        seen = self._tab_seen.get((user_id, tab))
        return seen is not None and self._clock() - seen < CONNECTED_FOR_SECONDS

    def connected(self, user_id: int) -> bool:
        if self._waiting[user_id] > 0:
            return True
        seen = self._last_seen.get(user_id)
        return seen is not None and self._clock() - seen < CONNECTED_FOR_SECONDS

    async def wait_connected(self, user_id: int) -> bool:
        """Whether one of the user's pages is there, waiting up to ``reconnect_seconds`` for one to come back."""
        start = self._clock()
        while not self.connected(user_id):
            if self._clock() - start >= self.reconnect_seconds:
                return False
            await asyncio.sleep(min(1.0, self.check_seconds))
        return True

    async def ask(self, user_id: int, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Wait for the user's browser to answer. Raises TimeoutError if it does not answer in time,
        or ConnectionError if the browser goes away before collecting the request."""
        request_id = secrets.token_urlsafe(16)
        request = _Request(user_id, payload, asyncio.get_running_loop().create_future())
        self._requests[request_id] = request
        self._queues[user_id].put_nowait(request_id)
        deadline = self._clock() + timeout
        lost_since: float | None = None  # when the last page of this user was last there
        try:
            while True:
                left = deadline - self._clock()
                if left <= 0:
                    raise TimeoutError
                try:
                    return await asyncio.wait_for(asyncio.shield(request.future), min(self.check_seconds, left))
                except TimeoutError:
                    if request.taken and not self._tab_alive(user_id, request.taker):
                        request.taken, request.taker = False, ""  # its page is gone: give it to the next one
                        self._queues[user_id].put_nowait(request_id)
                    if self.connected(user_id):
                        lost_since = None
                    elif not request.taken:
                        lost_since = self._clock() if lost_since is None else lost_since
                        if self._clock() - lost_since >= self.reconnect_seconds:
                            raise ConnectionError from None
        finally:
            self._requests.pop(request_id, None)

    async def next(self, user_id: int, wait: float, tab: str = "") -> dict[str, Any] | None:
        """The next request for this user's browser, waiting up to ``wait`` seconds for one."""
        self._last_seen[user_id] = self._tab_seen[(user_id, tab)] = self._clock()
        self._waiting[user_id] += 1
        self._tab_waiting[(user_id, tab)] += 1
        queue = self._queues[user_id]
        try:
            end = self._clock() + wait
            while True:
                left = end - self._clock()
                if left <= 0:
                    return None
                try:
                    request_id = await asyncio.wait_for(queue.get(), left)
                except TimeoutError:
                    return None
                request = self._requests.get(request_id)
                if request is None or request.future.done() or request.taken:
                    continue  # gave up already, or handed out again and taken meanwhile
                request.taken, request.taker = True, tab
                request.handed_out += 1
                return {"id": request_id, **request.payload}
        finally:
            self._waiting[user_id] -= 1
            self._tab_waiting[(user_id, tab)] -= 1
            self._last_seen[user_id] = self._tab_seen[(user_id, tab)] = self._clock()

    def answer(self, user_id: int, request_id: str, result: dict[str, Any]) -> bool:
        request = self._requests.get(request_id)
        if request is None or request.user_id != user_id or request.future.done():
            return False
        request.future.set_result(result)
        return True
