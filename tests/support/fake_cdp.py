"""Fake CDP client shared by core capability tests."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any


class FakeCDPClient:
    """Record commands and emit deterministic CDP events."""

    def __init__(self, *, cookie_response: list[dict[str, Any]] | None = None) -> None:
        self.commands: list[tuple[str, dict[str, Any], str | None]] = []
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.session_ids: dict[str, str] = {}
        self._next_session = 0
        self.cookie_response = cookie_response

    async def send(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        call_params = dict(params or {})
        self.commands.append((method, call_params, session_id))
        if method == "Target.getTargets":
            return {
                "targetInfos": [
                    {
                        "targetId": "target-1",
                        "type": "page",
                        "title": "First",
                        "url": "https://example.test/1",
                    },
                    {
                        "targetId": "target-2",
                        "type": "page",
                        "title": "Second",
                        "url": "https://example.test/2",
                    },
                    {
                        "targetId": "worker-1",
                        "type": "shared_worker",
                        "title": "Worker",
                        "url": "https://example.test/worker",
                    },
                ]
            }
        if method == "Target.createTarget":
            return {"targetId": call_params["url"].rsplit("/", 1)[-1]}
        if method == "Target.attachToTarget":
            self._next_session += 1
            session_id = f"session-{self._next_session}"
            self.session_ids[call_params["targetId"]] = session_id
            return {"sessionId": session_id}
        if method == "Target.detachFromTarget":
            self.session_ids = {
                target: session
                for target, session in self.session_ids.items()
                if session != call_params["sessionId"]
            }
            return {}
        if method == "Storage.getCookies":
            if self.cookie_response is not None:
                return {"cookies": self.cookie_response}
            return {
                "cookies": [
                    {
                        "name": "session",
                        "value": "secret",
                        "domain": "example.test",
                        "path": "/",
                        "secure": True,
                        "httpOnly": True,
                        "sameSite": "Strict",
                        "expires": 123.5,
                    },
                    {
                        "name": "theme",
                        "value": "dark",
                        "domain": "other.test",
                        "path": "/app",
                        "session": True,
                    },
                ]
            }
        if method == "Storage.setCookies":
            return {}
        if method == "Network.deleteCookies":
            return {}
        return {}

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        return self.events

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        return None
