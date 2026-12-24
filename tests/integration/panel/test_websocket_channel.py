"""ASGI-level WebSocket channel tests with a fake CDP-backed panel store."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from cells import json


pytest.importorskip("beeapi", reason="install cdp-buddy[panel] for ASGI tests")

from cdp_buddy.cdp import TargetInfo
from cdp_buddy.panel.app import DevToolService, app, settings
from cdp_buddy.panel.config import Settings
from cdp_buddy.panel.stores import PanelStore


class FakeCDPClient:
    """Deterministic CDP client used without opening a Chrome WebSocket."""

    def __init__(self) -> None:
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.commands: list[tuple[str, dict[str, Any]]] = []

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.commands.append((method, params or {}))
        if method == "Runtime.evaluate":
            return {"result": {"type": "number", "value": 2}}
        return {"ok": True}

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        return self.events

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        return None

    async def close(self) -> None:
        return None


class WebSocketHarness:
    """Drive one raw ASGI WebSocket connection from the client side."""

    def __init__(self, path: str, query: bytes) -> None:
        self.received: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.sent: list[dict[str, Any]] = []
        self.accepted = asyncio.Event()
        self.scope = {
            "type": "websocket",
            "asgi": {"version": "2.0", "spec_version": "2.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query,
            "headers": [
                (b"host", b"127.0.0.1:8622"),
                (b"origin", b"http://127.0.0.1:8622"),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8622),
            "subprotocols": [],
        }

    async def receive(self) -> dict[str, Any]:
        return await self.received.get()

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)
        if message["type"] == "websocket.accept":
            self.accepted.set()

    async def accept_handshake(self) -> None:
        await self.accepted.wait()

    def client_send(self, message: dict[str, Any]) -> None:
        self.received.put_nowait(message)

    def text_frames(self) -> list[dict[str, Any]]:
        return [json.loads(item["text"]) for item in self.sent if item["type"] == "websocket.send"]


async def _fake_service() -> DevToolService:
    client = FakeCDPClient()
    store = PanelStore(client, Settings())
    await store.handle_event(
        {
            "method": "Runtime.consoleAPICalled",
            "params": {
                "type": "log",
                "timestamp": 10,
                "args": [{"type": "string", "value": "hello"}],
            },
        }
    )
    await store.handle_event(
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "n1",
                "request": {"url": "https://example.com", "method": "GET"},
                "timestamp": 1,
            },
        }
    )
    await client.events.put(
        {
            "method": "Runtime.consoleAPICalled",
            "params": {
                "type": "log",
                "timestamp": 11,
                "args": [{"type": "string", "value": "world"}],
            },
        }
    )

    service = DevToolService()
    service.sessions["integration"] = store
    service.targets_by_session["integration"] = TargetInfo(
        target_id="target-1",
        type="page",
        title="Integration",
        url="https://example.com",
        web_socket_debugger_url="ws://127.0.0.1:9222/devtools/page/target-1",
    )
    return service


async def test_channel_hello_snapshots_commands_events_and_invalid_frames(running_app, monkeypatch):
    monkeypatch.setattr("cdp_buddy.panel.app.settings", replace(settings, access_token="secret"))
    service = await _fake_service()
    app._resources._add("devtool", service)
    harness = WebSocketHarness("/api/sessions/integration/channel", b"foo=1&token=secret")
    harness.client_send({"type": "websocket.connect"})
    connection = asyncio.create_task(app(harness.scope, harness.receive, harness.send))

    try:
        await asyncio.wait_for(harness.accept_handshake(), timeout=2)

        harness.client_send(
            {
                "type": "websocket.receive",
                "text": json.dumps(
                    {
                        "type": "command",
                        "commandId": "c1",
                        "channel": "console",
                        "method": "evaluate",
                        "params": {"expression": "1 + 1"},
                    }
                ),
            }
        )
        harness.client_send({"type": "websocket.receive", "text": "{bad json"})
        harness.client_send({"type": "websocket.disconnect", "code": 1000})

        await asyncio.wait_for(connection, timeout=3)
        frames = harness.text_frames()

        assert frames[0]["type"] == "hello"
        assert frames[0]["session"] == "integration"
        snapshots = [frame for frame in frames if frame["type"] == "snapshot"]
        assert {frame["channel"] for frame in snapshots} == {"elements", "console", "network"}
        console_snapshot = next(frame for frame in snapshots if frame["channel"] == "console")
        assert console_snapshot["payload"]["entries"][-1]["text"] == "hello"
        network_snapshot = next(frame for frame in snapshots if frame["channel"] == "network")
        assert network_snapshot["payload"]["requests"][-1]["requestId"] == "n1"

        command_result = next(frame for frame in frames if frame.get("commandId") == "c1")
        assert command_result["ok"] is True
        assert command_result["data"]["result"]["value"] == 2

        live_event = next(
            frame for frame in frames if frame["type"] == "event" and frame["channel"] == "console"
        )
        assert live_event["payload"]["text"] == "world"
        invalid = next(frame for frame in frames if frame["code"] == "invalid_message")
        assert invalid["type"] == "error"

        evaluate_commands = [
            command
            for command in service.store("integration").client.commands
            if command[0] == "Runtime.evaluate"
        ]
        assert evaluate_commands[0][1]["expression"] == "1 + 1"
    finally:
        monkeypatch.undo()
