"""MCP cookie wiring through the real CookieManager and fake CDP transport."""

from __future__ import annotations

import pytest
from cells import json
from mcp.server.mcpserver.exceptions import ToolError

from cdp_buddy.core.cookies import CookieManager
from cdp_buddy.core.tabs import TabManager
from cdp_buddy.mcp.server import CDPBrowserSession, create_mcp_server
from tests.support.fake_cdp import FakeCDPClient


@pytest.mark.asyncio
async def test_mcp_cookie_tools_wire_scope_and_mutation_contract() -> None:
    client = FakeCDPClient(
        cookie_response=[
            {"name": "child", "domain": "www.example.test", "path": "/", "value": "test-secret"},
            {"name": "outside", "domain": "notexample.test", "path": "/", "value": "outside"},
        ]
    )
    session = CDPBrowserSession()
    tabs = TabManager(client)
    session.tabs = tabs
    session.cookies = CookieManager(client, tabs=tabs)
    await tabs.start()
    try:
        server = create_mcp_server(session)
        metadata = await server.call_tool("list_cookies", {"domains": ["example.test"]})
        assert [json.loads(item.text)["name"] for item in metadata.content] == ["child"]
        assert "value" not in json.loads(metadata.content[0].text)
        assert "test-secret" not in metadata.content[0].text

        record = await server.call_tool(
            "list_cookies",
            {
                "domains": ["example.test"],
                "include_values": True,
                "browser_context_id": "ctx-test",
            },
        )
        assert json.loads(record.content[0].text)["value"] == "test-secret"
        assert client.commands[-1] == ("Storage.getCookies", {"browserContextId": "ctx-test"}, None)

        result = await server.call_tool(
            "set_cookies",
            {
                "cookies": [{"name": "new", "value": "mock", "domain": "example.test"}],
                "browser_context_id": "ctx-test",
            },
        )
        assert json.loads(result.content[0].text) == {"changed": True, "count": 1}
        assert client.commands[-1][0] == "Storage.setCookies"
        assert client.commands[-1][1]["browserContextId"] == "ctx-test"

        with pytest.raises(ToolError, match="explicit confirmation"):
            await server.call_tool("delete_cookies", {"domains": ["example.test"]})
        assert all(method != "Network.deleteCookies" for method, _, _ in client.commands)

        attached = await tabs.attach_tab("target-1")
        deleted = await server.call_tool(
            "delete_cookies",
            {
                "domains": ["example.test"],
                "names": ["child"],
                "confirm": True,
            },
        )
        assert json.loads(deleted.content[0].text) == {"changed": True, "count": 1}
        assert (
            "Network.deleteCookies",
            {"name": "child", "domain": "www.example.test"},
            attached.session_id,
        ) in client.commands
    finally:
        await tabs.stop()
