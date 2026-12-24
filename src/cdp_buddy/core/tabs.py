"""Multi-tab target management over a browser-level CDP connection."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.contracts import TabCommandResult, TabEvent, TabSummary
from cdp_buddy.tracing import traced


LOGGER = logging.getLogger(__name__)


class TabManagerError(CDPError):
    """Raised when tab management cannot complete safely."""


class TabManager:
    """Own a browser WebSocket and route flat sessions to tab targets.

    The manager deliberately uses Target domain commands rather than one
    WebSocket per tab. This gives every event an explicit sessionId and makes
    event attribution a first-class behavior instead of an upper-layer guess.
    """

    def __init__(self, client: Any) -> None:
        self.client = client
        self.targets: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, str] = {}
        self.targets_by_session: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._event_listeners: list[Callable[[TabEvent], Awaitable[None]]] = []
        self._event_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._pump_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Enable target discovery and load the current tab list."""
        self._event_queue = self.client.subscribe()
        self._pump_task = asyncio.create_task(
            self._route_events(), name="cdp-tab-manager-event-router"
        )
        await self.client.send("Target.setDiscoverTargets", {"discover": True})
        await self.refresh()

    async def stop(self) -> None:
        """Detach all managed sessions and stop event routing."""
        if self._pump_task is not None:
            self._pump_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pump_task
            self._pump_task = None

        async with self._lock:
            for session_id in list(self.targets_by_session):
                # A previously stopped Chrome may already have detached.
                await self._detach(session_id)

            if self._event_queue is not None:
                self.client.unsubscribe(self._event_queue)
                self._event_queue = None

            self.targets.clear()
            self.sessions.clear()
            self.targets_by_session.clear()

    def on_event(self, listener: Callable[[TabEvent], Awaitable[None]]) -> None:
        """Register an async listener for attributed tab events."""
        self._event_listeners.append(listener)

    @traced
    async def refresh(self) -> list[TabSummary]:
        """Refresh the registry from Target.getTargets."""
        result = await self.client.send("Target.getTargets", {})
        targets = result.get("targetInfos", [])
        if not isinstance(targets, list):
            raise TabManagerError("Target.getTargets returned malformed targetInfos")

        async with self._lock:
            known = self.targets
            self.targets = {
                str(item["targetId"]): item
                for item in targets
                if isinstance(item, dict) and "targetId" in item
            }
            for target_id in set(known) - set(self.targets):
                session_id = self.sessions.pop(target_id, None)
                if session_id is not None:
                    self.targets_by_session.pop(session_id, None)
        return self.list_tabs()

    @traced
    def list_tabs(self) -> list[TabSummary]:
        """Return page and tab targets in registry order."""
        summaries: list[TabSummary] = []
        for target_id, info in self.targets.items():
            if info.get("type") not in {"page", "tab"}:
                continue
            session_id = self.sessions.get(target_id)
            summaries.append(
                TabSummary(
                    target_id=target_id,
                    type=str(info.get("type", "unknown")),
                    title=str(info.get("title", "")),
                    url=str(info.get("url", "")),
                    attached=session_id is not None,
                    session_id=session_id,
                )
            )
        return summaries

    @traced
    async def create_tab(self, url: str = "about:blank") -> TabCommandResult:
        """Create a tab and return its target identity without attaching."""
        result = await self.client.send("Target.createTarget", {"url": url})
        if not result.get("targetId"):
            raise TabManagerError("Target.createTarget returned no targetId")
        target_id = str(result["targetId"])
        await self.refresh()
        return TabCommandResult(target_id=target_id, success=True)

    @traced
    async def activate_tab(self, target_id: str) -> TabCommandResult:
        """Bring an existing tab to the foreground."""
        self._require_known_target(target_id)
        await self.client.send("Target.activateTarget", {"targetId": target_id})
        return TabCommandResult(target_id=target_id, success=True)

    @traced
    async def close_tab(self, target_id: str) -> TabCommandResult:
        """Close a tab and detach the managed session when present."""
        async with self._lock:
            self._require_known_target(target_id)
            session_id = self.sessions.get(target_id)
            if session_id is not None:
                await self._detach(session_id)
            await self.client.send("Target.closeTarget", {"targetId": target_id})
            self.targets.pop(target_id, None)
            session_id = self.sessions.get(target_id)
            if session_id is not None:
                self._forget_session(session_id)
        return TabCommandResult(target_id=target_id, success=True)

    @traced
    async def attach_tab(self, target_id: str) -> TabCommandResult:
        """Attach to a tab using flat session mode."""
        # The existing registry lock owns the entire attach handshake, not
        # just the dictionary updates. Concurrent MCP callers must reuse the
        # one flat session rather than issue duplicate Target.attachToTarget.
        async with self._lock:
            self._require_known_target(target_id)
            existing = self.sessions.get(target_id)
            if existing is not None:
                return TabCommandResult(target_id=target_id, success=True, session_id=existing)

            result = await self.client.send(
                "Target.attachToTarget", {"targetId": target_id, "flatten": True}
            )
            if not result.get("sessionId"):
                raise TabManagerError("Target.attachToTarget returned no sessionId")
            session_id = str(result["sessionId"])
            self._require_known_target(target_id)
            self._remember_session(target_id, session_id)
            return TabCommandResult(target_id=target_id, success=True, session_id=session_id)

    @traced
    async def send_to_tab(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send a command to one attached tab session."""
        target_id = self.targets_by_session.get(session_id)
        if target_id is None:
            raise TabManagerError("tab session is not attached")
        return await self.client.send(
            method,
            params or {},
            session_id=session_id,
        )

    def _remember_session(self, target_id: str, session_id: str) -> None:
        previous = self.sessions.get(target_id)
        if previous is not None and previous != session_id:
            self._forget_session(previous)
        self.sessions[target_id] = session_id
        self.targets_by_session[session_id] = target_id

    def _forget_session(self, session_id: str) -> None:
        target_id = self.targets_by_session.pop(session_id, None)
        if target_id is not None and self.sessions.get(target_id) == session_id:
            self.sessions.pop(target_id, None)

    async def _detach(self, session_id: str) -> None:
        self._forget_session(session_id)
        # A closed target or disconnected browser may have removed the session.
        with contextlib.suppress(CDPError):
            await self.client.send("Target.detachFromTarget", {"sessionId": session_id})

    def _require_known_target(self, target_id: str) -> None:
        if target_id not in self.targets:
            raise TabManagerError(f"unknown tab target: {target_id}")

    async def _route_events(self) -> None:
        queue = self._event_queue
        if queue is None:
            return
        while True:
            event = await queue.get()
            try:
                await self._dispatch_event(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A malformed event or faulty projection must not turn one bad
                # callback into a permanently dead router and silent network log.
                LOGGER.exception("CDP tab event routing failed; event ignored: %s", exc)

    async def _dispatch_event(self, event: dict[str, Any]) -> None:
        method = event.get("method")
        if method == "Target.attachedToTarget":
            params = event.get("params", {})
            target_id = str(params.get("targetInfo", {}).get("targetId", ""))
            session_id = str(params.get("sessionId", ""))
            if target_id in self.targets and session_id:
                self._remember_session(target_id, session_id)
            return

        if method == "Target.detachedFromTarget":
            session_id = str(event.get("params", {}).get("sessionId", ""))
            self._forget_session(session_id)
            return

        if method == "Target.targetCreated" or method == "Target.targetInfoChanged":
            info = event.get("params", {}).get("targetInfo", {})
            if info.get("targetId") is not None:
                self.targets[str(info["targetId"])] = info
            return

        if method == "Target.targetDestroyed":
            target_id = str(event.get("params", {}).get("targetId", ""))
            session_id = self.sessions.pop(target_id, None)
            if session_id is not None:
                self.targets_by_session.pop(session_id, None)
            self.targets.pop(target_id, None)
            return

        if method in {"__disconnected__"}:
            self.targets_by_session.clear()
            self.sessions.clear()
            return

        target_id = self.targets_by_session.get(str(event.get("sessionId", "")))
        if target_id is None:
            return
        tab_event = TabEvent(
            target_id=target_id,
            session_id=str(event.get("sessionId", "")),
            method=str(method or ""),
            params=event.get("params", {}),
        )
        for listener in list(self._event_listeners):
            result = listener(tab_event)
            if inspect.isawaitable(result):
                await result
