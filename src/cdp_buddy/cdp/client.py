"""Minimal Chrome DevTools Protocol discovery and WebSocket client."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import httpx
import websockets
from cells import json

from cdp_buddy.tracing import traced


class CDPError(RuntimeError):
    """Base error for CDP transport and protocol failures."""


class CDPCommandError(CDPError):
    """A CDP command returned an error response."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"CDP error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class CDPConnectionClosed(CDPError):  # noqa
    """The CDP WebSocket is closed or was never opened."""


@dataclass(frozen=True, slots=True)
class TargetInfo:
    """A subset of Chrome's `/json/list` target representation."""

    target_id: str
    type: str
    title: str
    url: str
    web_socket_debugger_url: str


class CDPDiscovery:
    """Discover loopback Chrome HTTP and WebSocket endpoints."""

    def __init__(self, origin: str, *, timeout: float = 2.0) -> None:
        self.origin = origin.rstrip("/")
        self.timeout = timeout

    async def version(self) -> dict[str, Any]:
        # CDP discovery is always local-loopback control traffic; never route
        # it through user or system HTTP proxy environment variables.
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            response = await client.get(urljoin(self.origin + "/", "json/version"))
            response.raise_for_status()
            return response.json()

    async def browser_web_socket_url(self) -> str:
        """Return the browser-level WebSocket endpoint from `/json/version`."""
        version = await self.version()
        url = version.get("webSocketDebuggerUrl")
        if not isinstance(url, str) or not url:
            raise CDPError("Chrome /json/version did not return webSocketDebuggerUrl")
        return url

    async def targets(self) -> list[TargetInfo]:
        # Local CDP discovery must bypass proxy environment variables.
        async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
            response = await client.get(urljoin(self.origin + "/", "json/list"))
            response.raise_for_status()
            raw = response.json()

        return [
            TargetInfo(
                target_id=item["id"],
                type=item["type"],
                title=item.get("title", ""),
                url=item.get("url", ""),
                web_socket_debugger_url=item["webSocketDebuggerUrl"],
            )
            for item in raw
            if item.get("webSocketDebuggerUrl")
        ]


class CDPWebSocketClient:
    """One WebSocket connection with CDP id/result/event demultiplexing."""

    def __init__(self, url: str, *, timeout: float = 20.0) -> None:
        self.url = url
        self.timeout = timeout
        self._websocket: websockets.ClientConnection | None = None
        self._next_id = itertools.count(1)
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._listeners: dict[str, list[asyncio.Queue[dict[str, Any]]]] = defaultdict(list)
        self._send_lock = asyncio.Lock()
        self._receive_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def connected(self) -> bool:
        return self._websocket is not None and not self._closed

    async def connect(self) -> None:
        if self.connected:
            return
        try:
            self._websocket = await websockets.connect(
                self.url,
                max_size=64 * 1024 * 1024,
                ping_interval=20,
                ping_timeout=20,
                close_timeout=5,
            )
        except Exception as exc:
            raise CDPError(f"cannot connect to Chrome target: {exc}") from exc
        self._closed = False
        self._receive_task = asyncio.create_task(
            self._receive_loop(), name=f"cdp-receive:{self.url[-12:]}"
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        websocket = self._websocket
        self._websocket = None

        if self._receive_task is not None:
            self._receive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, CDPConnectionClosed):
                await self._receive_task
            self._receive_task = None

        for future in self._pending.values():
            if not future.done():
                future.set_exception(CDPConnectionClosed("CDP WebSocket closed"))
        self._pending.clear()

        if websocket is not None:
            with contextlib.suppress(Exception):
                await websocket.close()

    @traced
    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.connected or self._websocket is None:
            raise CDPConnectionClosed("CDP WebSocket is not connected")

        command_id = next(self._next_id)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[command_id] = future
        command: dict[str, Any] = {
            "id": command_id,
            "method": method,
            "params": params or {},
        }
        if session_id is not None:
            command["sessionId"] = session_id
        message = json.dumps(command, separators=(",", ":"), ensure_ascii=False)
        try:
            async with self._send_lock:
                await self._websocket.send(message)
            return await asyncio.wait_for(future, timeout=self.timeout)
        except websockets.ConnectionClosed as exc:
            # Never leak transport exceptions across the CDP boundary.
            raise CDPConnectionClosed(f"Chrome WebSocket disconnected: {exc}") from exc
        except TimeoutError as exc:
            raise CDPError(f"CDP command timed out: {method}") from exc
        finally:
            self._pending.pop(command_id, None)

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        """Subscribe to all CDP events through a bounded queue."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=5000)
        self._listeners["*"].append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        queues = self._listeners.get("*", [])
        if queue in queues:
            queues.remove(queue)

    async def _receive_loop(self) -> None:
        websocket = self._websocket
        if websocket is None:
            raise CDPConnectionClosed("receive loop started without a WebSocket")
        try:
            async for raw in websocket:
                message = json.loads(raw)
                if "id" in message:
                    future = self._pending.get(int(message["id"]))
                    if future is not None and not future.done():
                        if "error" in message:
                            error = message["error"]
                            future.set_exception(
                                CDPCommandError(
                                    error.get("code", -32000),
                                    error.get("message", "unknown CDP error"),
                                    error.get("data"),
                                )
                            )
                        else:
                            future.set_result(message.get("result", {}))
                    continue

                if "method" in message:
                    event = {
                        "method": message["method"],
                        "params": message.get("params", {}),
                    }
                    if message.get("sessionId") is not None:
                        event["sessionId"] = message["sessionId"]
                    for queue in list(self._listeners.get("*", [])):
                        self._put_event(queue, event)
        except websockets.ConnectionClosed as exc:
            error = CDPConnectionClosed(f"Chrome WebSocket disconnected: {exc}")
        except Exception as exc:
            error = CDPConnectionClosed(f"Chrome WebSocket receive failed: {exc}")
        else:
            error = CDPConnectionClosed("Chrome WebSocket receive loop stopped")

        self._closed = True
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
        for queue in self._listeners.get("*", []):
            self._put_event(queue, {"method": "__disconnected__", "params": {"error": str(error)}})

    @staticmethod
    def _put_event(queue: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
            queue.put_nowait(event)
