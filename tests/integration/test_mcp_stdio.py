"""Real MCP stdio and CDP socket regression, without launching Chrome."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
import websockets
from cells import json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cdp_buddy import __version__


@pytest.mark.asyncio
async def test_stdio_concurrent_target_calls_share_flat_session() -> None:
    commands: list[str] = []

    async def websocket_handler(ws):
        async for raw in ws:
            message = json.loads(raw)
            method = message["method"]
            commands.append(method)
            if method == "Target.getTargets":
                result = {
                    "targetInfos": [
                        {
                            "targetId": "target-a",
                            "type": "page",
                            "title": "Fake",
                            "url": "about:blank",
                        }
                    ]
                }
            elif method == "Target.attachToTarget":
                await asyncio.sleep(0.02)
                result = {"sessionId": "session-a"}
            elif method == "Runtime.evaluate":
                assert message.get("sessionId") == "session-a"
                result = {"result": {"type": "number", "value": 42}}
            else:
                result = {}
            await ws.send(json.dumps({"id": message["id"], "result": result}))

    async with websockets.serve(websocket_handler, "127.0.0.1", 0) as server:
        websocket_port = server.sockets[0].getsockname()[1]

        async def discovery_handler(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                content = json.dumps(
                    {
                        "Browser": "Fake-CDP",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{websocket_port}/devtools/browser/test",
                    }
                ).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                    + f"Content-Length: {len(content)}\r\n\r\n".encode()
                    + content
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        http_server = await asyncio.start_server(discovery_handler, "127.0.0.1", 0)
        async with http_server:
            port = http_server.sockets[0].getsockname()[1]
            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "cdp_buddy", "mcp", "serve", "--chrome-port", str(port)],
                cwd=Path(__file__).resolve().parents[2] / "src",
            )
            async with (
                asyncio.timeout(30),
                stdio_client(parameters) as (reader, writer),
                ClientSession(reader, writer, read_timeout_seconds=8) as mcp,
            ):
                initialized = await mcp.initialize()
                assert initialized.server_info.version == __version__
                assert len((await mcp.list_tools()).tools) == 40

                async def call(name, arguments):
                    response = await mcp.call_tool(name, arguments)
                    assert not response.is_error, response
                    return json.loads(response.content[0].text)

                info = await call("server_info", {})
                assert info["version"] == __version__
                assert (await call("connect_browser", {}))["connected"]
                tabs = await call("list_tabs", {})
                assert (tabs[0] if isinstance(tabs, list) else tabs)["targetId"] == "target-a"
                results = await asyncio.gather(
                    *(
                        call("evaluate_tab_script", {"target_id": "target-a", "expression": "42"})
                        for _ in range(16)
                    )
                )
                assert all(result["value"] == 42 for result in results)
                assert commands.count("Target.attachToTarget") == 1
