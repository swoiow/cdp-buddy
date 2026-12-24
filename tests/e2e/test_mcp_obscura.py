"""Opt-in real-engine form contract: local fixtures only, no Chrome dependency."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
from pathlib import Path

import httpx
import pytest
from cells import json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cdp_buddy import __version__


OBSCURA_BIN = os.environ.get("CDP_BUDDY_OBSCURA_BIN")
HTML = b"""<!doctype html><title>Form contract</title>
<form>
  <input id="name" value="initial">
  <input id="password" type="password" value="old">
  <textarea id="notes">old notes</textarea>
  <select id="choice"><option value="a">A</option><option value="b">B</option></select>
  <input id="number" type="number" value="5">
  <input id="blocked" oninput="this.value='blocked'">
  <input id="cascade" oninput="document.querySelector('#name').value='changed-by-page'">
  <button type="button" id="submit" onclick="window.submissions += 1">Submit</button>
</form><script>window.submissions = 0;</script>"""


@pytest.mark.asyncio
@pytest.mark.skipif(not OBSCURA_BIN, reason="set CDP_BUDDY_OBSCURA_BIN for real CDP integration")
async def test_obscura_fill_form_verifies_before_submission(tmp_path: Path) -> None:
    async def fixture(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nConnection: close\r\n"
                + f"Content-Length: {len(HTML)}\r\n\r\n".encode()
                + HTML
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(fixture, "127.0.0.1", 0)
    async with server:
        fixture_port = server.sockets[0].getsockname()[1]
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cdp_port = sock.getsockname()[1]
        assert OBSCURA_BIN is not None
        binary = str(Path(OBSCURA_BIN).expanduser().resolve())
        origin = f"http://127.0.0.1:{cdp_port}"
        # Keep the test CDP listener local, use a temporary browser profile,
        # and allow private-network navigation only for the local fixture.
        process = await asyncio.create_subprocess_exec(
            binary,
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(cdp_port),
            "--allow-private-network",
            "--storage-dir",
            str(tmp_path / "profile"),
            "--max-connections",
            "4",
            cwd=tmp_path,
            env={key: val for key, val in os.environ.items() if not key.startswith("OBSCURA_")},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(15), httpx.AsyncClient(trust_env=False, timeout=0.3) as http:
                while True:
                    if process.returncode is not None:
                        pytest.fail(f"Obscura exited with {process.returncode}")
                    try:
                        if (await http.get(origin + "/json/version")).is_success:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.1)

            parameters = StdioServerParameters(
                command=sys.executable,
                args=["-m", "cdp_buddy", "mcp", "serve", "--chrome-port", str(cdp_port)],
                cwd=Path(__file__).resolve().parents[2] / "src",
            )
            async with (
                asyncio.timeout(45),
                stdio_client(parameters) as (reader, writer),
                ClientSession(reader, writer, read_timeout_seconds=10) as mcp,
            ):
                await mcp.initialize()
                assert len((await mcp.list_tools()).tools) == 40

                async def call(tool, args):
                    response = await mcp.call_tool(tool, args)
                    assert not response.is_error, response
                    return json.loads(response.content[0].text)

                assert (await call("server_info", {}))["version"] == __version__
                assert (await call("connect_browser", {}))["connected"]
                target = (await call("create_tab", {}))["targetId"]
                await call(
                    "navigate_tab",
                    {
                        "target_id": target,
                        "url": f"http://127.0.0.1:{fixture_port}/",
                        "timeout": 5,
                    },
                )
                fields = [
                    {"selector": "#name", "value": "replacement"},
                    {"selector": "#password", "value": "test-secret"},
                    {"selector": "//textarea[@id='notes']", "query_type": "xpath", "value": ""},
                    {"selector": "#choice", "value": "b"},
                    {"selector": "#number", "value": "42"},
                ]
                filled = await call("fill_form", {"target_id": target, "fields": fields})
                assert filled["verified"] is True and not filled["submitted"]
                value = await call(
                    "evaluate_tab_script",
                    {
                        "target_id": target,
                        "expression": "['#name','#password','#notes','#choice','#number'].map(s=>document.querySelector(s).value)",
                    },
                )
                assert value["value"] == ["replacement", "test-secret", "", "b", "42"]

                failed = await mcp.call_tool(
                    "fill_form",
                    {
                        "target_id": target,
                        "fields": [{"selector": "#blocked", "value": "check-secret"}],
                        "submit_selector": "#submit",
                    },
                )
                assert failed.is_error, failed
                text = " ".join(item.text for item in failed.content if item.type == "text")
                assert (
                    "verification failed" in text
                    and "#blocked" in text
                    and "check-secret" not in text
                )
                counter = await call(
                    "evaluate_tab_script",
                    {
                        "target_id": target,
                        "expression": "window.submissions",
                    },
                )
                assert counter["value"] == 0

                cascade = await mcp.call_tool(
                    "fill_form",
                    {
                        "target_id": target,
                        "fields": [
                            {"selector": "#name", "value": "first"},
                            {"selector": "#cascade", "value": "second"},
                        ],
                        "submit_selector": "#submit",
                    },
                )
                assert cascade.is_error
                assert "#name" in " ".join(i.text for i in cascade.content if i.type == "text")
                unchecked = await call(
                    "fill_form",
                    {
                        "target_id": target,
                        "fields": [{"selector": "#name", "value": "unchecked"}],
                        "verify": False,
                    },
                )
                assert unchecked["verified"] is False and unchecked["submitted"] is False
                successful = await call(
                    "fill_form",
                    {
                        "target_id": target,
                        "fields": [{"selector": "#name", "value": "submitted"}],
                        "submit_selector": "#submit",
                    },
                )
                assert successful["verified"] and successful["submitted"]
                counter = await call(
                    "evaluate_tab_script",
                    {
                        "target_id": target,
                        "expression": "window.submissions",
                    },
                )
                assert counter["value"] == 1
                await call("close_tab", {"target_id": target})
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 5)
                except TimeoutError:
                    process.kill()
                    await process.wait()
