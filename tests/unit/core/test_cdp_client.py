"""CDP transport command contract."""

from __future__ import annotations

import pytest
from cells import json

from cdp_buddy.cdp import CDPCommandError, CDPWebSocketClient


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
