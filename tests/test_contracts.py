"""Tests for panel stores and CDP command contracts."""

from __future__ import annotations

import pytest
from cells import json

from cdp_buddy.cdp import CDPCommandError, CDPWebSocketClient
from cdp_buddy.panel.config import Settings
from cdp_buddy.panel.contracts import ClientMessage, Envelope
from cdp_buddy.panel.stores import PanelStore


@pytest.mark.asyncio
async def test_client_send_and_command_error(monkeypatch):
    client = CDPWebSocketClient("ws://ignored")
    sent: list[str] = []

    class FakeWebSocket:
        async def send(self, raw):
            sent.append(raw)
            message = json.loads(raw)
            if message["method"] == "bad":
                client._receive_loop = lambda: None  # no event receiver in this test
                future = client._pending[message["id"]]
                future.set_exception(CDPCommandError(-32000, "bad method"))
            else:
                client._pending[message["id"]].set_result({"ok": True})

    client._websocket = FakeWebSocket()
    client._closed = False
    result = await client.send("DOM.enable")
    assert result == {"ok": True}
    assert json.loads(sent[0])["method"] == "DOM.enable"

    with pytest.raises(CDPCommandError):
        await client.send("bad")


@pytest.mark.asyncio
async def test_network_store_aggregates_request_lifecycle():
    client = CDPWebSocketClient("ws://ignored")
    store = PanelStore(client, Settings(max_network_entries=2))

    events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "r1",
                "loaderId": "l1",
                "request": {
                    "url": "https://example.com/api",
                    "method": "GET",
                    "headers": {"accept": "*/*"},
                },
                "timestamp": 1.0,
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "r1",
                "timestamp": 1.2,
                "type": "Fetch",
                "response": {
                    "url": "https://example.com/api",
                    "status": 200,
                    "statusText": "OK",
                    "mimeType": "application/json",
                    "headers": {"content-type": "application/json"},
                },
            },
        },
        {
            "method": "Network.loadingFinished",
            "params": {"requestId": "r1", "timestamp": 1.4, "encodedDataLength": 123},
        },
    ]

    updates = [update for event in events for update in await store.handle_event(event)]
    assert updates[-1]["payload"]["status"] == 200
    assert updates[-1]["payload"]["durationMs"] == 400.0
    assert updates[-1]["payload"]["encodedDataLength"] == 123


@pytest.mark.asyncio
async def test_console_and_network_snapshots_are_stable():
    client = CDPWebSocketClient("ws://ignored")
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

    snapshots = {snapshot["channel"]: snapshot["payload"] for snapshot in store.snapshots()}
    assert snapshots["console"]["entries"][-1]["text"] == "hello"
    assert snapshots["network"]["requests"][-1]["requestId"] == "n1"


def test_client_and_server_envelope_contracts():
    command = ClientMessage.model_validate(
        {
            "type": "command",
            "commandId": "c1",
            "channel": "console",
            "method": "evaluate",
            "params": {"expression": "1"},
        }
    )
    assert command.channel == "console"

    envelope = Envelope.model_validate(
        {"type": "command_result", "commandId": "c1", "ok": True, "data": {"result": 2}}
    )
    encoded = envelope.model_dump(by_alias=True)
    assert encoded["commandId"] == "c1"


def test_all_domain_errors_surface_through_mcp_wrapper() -> None:
    """QA P0-05: every domain error must be a CDPError, or the MCP tool
    wrapper cannot surface it and the client sees a generic failure."""
    from cdp_buddy.cdp import CDPError
    from cdp_buddy.core.chrome_launcher import ChromeLaunchError
    from cdp_buddy.core.cookies import CookieManagerError
    from cdp_buddy.core.dom_query import DomQueryError
    from cdp_buddy.core.observe import ObservationCenterError
    from cdp_buddy.core.page import PageDriverError
    from cdp_buddy.core.tabs import TabManagerError

    for error in (
        ChromeLaunchError,
        CookieManagerError,
        DomQueryError,
        ObservationCenterError,
        PageDriverError,
        TabManagerError,
    ):
        assert issubclass(error, CDPError), error
