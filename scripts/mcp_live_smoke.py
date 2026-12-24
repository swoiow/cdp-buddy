"""Non-destructive live Chrome smoke test for the CDP MCP core.

The script starts an isolated Chrome profile, creates two local tabs, attaches
flat sessions, captures DOM snapshots, reads cookie metadata only, and records
network events attributed to each tab. It never writes or deletes cookies.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from cells import json

from cdp_buddy.cdp import CDPDiscovery, CDPWebSocketClient
from cdp_buddy.core.cookies import CookieManager
from cdp_buddy.core.dom_query import DomQueryEngine
from cdp_buddy.core.page import PageDriver
from cdp_buddy.core.tabs import TabManager
from cdp_buddy.mcp.server import TabEventLog


ProcessLike = Any
DiscoveryFactory = Callable[[str], Any]
ClientFactory = Callable[[str, float], Any]


class _ExternalProcess:
    """No-op handle for Chrome that is owned by an external supervisor."""

    returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        raise AssertionError("an externally launched Chrome must not be terminated")

    def kill(self) -> None:
        raise AssertionError("an externally launched Chrome must not be killed")

    def wait(self, timeout: float | None = None) -> int:
        raise AssertionError("an externally launched Chrome is not owned by the smoke runner")


def build_parser() -> argparse.ArgumentParser:
    """Build the live smoke CLI parser."""
    parser = argparse.ArgumentParser(description="Run a non-destructive CDP smoke test")
    parser.add_argument(
        "--chrome",
        default=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        help="Chrome executable path",
    )
    parser.add_argument("--chrome-port", type=int, default=9333)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--visible", action="store_true")
    parser.add_argument(
        "--connect-only",
        action="store_true",
        help=(
            "use an already-running Chrome debugging endpoint instead of launching "
            "Chrome; suitable for an external supervisor such as gad exec"
        ),
    )
    parser.add_argument("--json-report", type=Path, default=None)
    return parser


def build_chrome_command(
    chrome: str, port: int, user_data_dir: Path, *, visible: bool
) -> list[str]:
    """Build a sandbox-preserving isolated Chrome command."""
    command = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "--remote-allow-origins=*",
        "--disable-crash-reporter",
        "--disable-crashpad",
        "--disable-gpu",
        # Windows CI and browser-for-testing builds can exit immediately with
        # "GPU process isn't usable" when the GPU process cannot start. This
        # does not disable the renderer sandbox.
        "--in-process-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "about:blank",
    ]
    if not visible:
        command.extend(["--headless=new", "--window-size=1280,900"])
    return command


async def run_smoke(
    chrome: str,
    port: int,
    timeout: float,
    *,
    visible: bool = False,
    user_data_dir: Path | None = None,
    process: ProcessLike | None = None,
    discovery_factory: DiscoveryFactory | None = None,
    client_factory: ClientFactory | None = None,
    connect_only: bool = False,
) -> dict[str, Any]:
    """Run the smoke test and return a JSON-safe report."""
    with ExitStack() as stack:
        if connect_only and process is None:
            process = _ExternalProcess()
        if process is None:
            if user_data_dir is None:
                user_data_dir = Path(
                    stack.enter_context(tempfile.TemporaryDirectory(prefix="cdp-smoke-"))
                )
            command = build_chrome_command(chrome, port, user_data_dir, visible=visible)
            process = subprocess.Popen(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        origin = f"http://127.0.0.1:{port}"
        discovery = (
            discovery_factory(origin)
            if discovery_factory
            else CDPDiscovery(origin, timeout=timeout)
        )

        started_at = time.time()
        connected = False
        websocket_url: str | None = None
        client = None
        tabs = None
        created_targets: list[str] = []
        try:
            deadline = time.monotonic() + timeout
            last_error: Exception | None = None
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(
                        "Chrome exited during startup with code "
                        f"{process.returncode}; endpoint {origin} never became ready"
                    )
                try:
                    websocket_url = await discovery.browser_web_socket_url()
                    connected = True
                    break
                except Exception as exc:
                    last_error = exc
                    await asyncio.sleep(0.2)
            if not connected or websocket_url is None:
                raise RuntimeError(f"Chrome endpoint did not become ready: {last_error}")

            client = (
                client_factory(websocket_url, timeout)
                if client_factory
                else CDPWebSocketClient(websocket_url, timeout=timeout)
            )
            await client.connect()
            tabs = TabManager(client)
            cookies = CookieManager(client)
            dom = DomQueryEngine()
            events = TabEventLog()
            tabs.on_event(events.record)
            await tabs.start()
            # Let the event pump enter its receive loop before smoke traffic so
            # in-memory transports have deterministic attribution.
            await asyncio.sleep(0)

            tab_a = await tabs.create_tab("data:text/html,<main id='tab-a'>Alpha</main>")
            created_targets.append(tab_a.target_id)
            tab_b = await tabs.create_tab("data:text/html,<main id='tab-b'>Beta</main>")
            created_targets.append(tab_b.target_id)
            attached_a = await tabs.attach_tab(tab_a.target_id)
            attached_b = await tabs.attach_tab(tab_b.target_id)

            page = PageDriver(tabs, command_timeout=timeout)
            await page.navigate(
                attached_a.session_id, "data:text/html,<main id='tab-a'>Alpha</main>"
            )
            await page.navigate(
                attached_b.session_id, "data:text/html,<main id='tab-b'>Beta</main>"
            )

            query_results: dict[str, Any] = {}
            for label, session_id in (
                ("tab-a", attached_a.session_id),
                ("tab-b", attached_b.session_id),
            ):
                snapshot = await tabs.send_to_tab(
                    session_id, "DOMSnapshot.captureSnapshot", dom.capture_params()
                )
                indexes = dom.resolve_snapshot(snapshot)
                matched = dom.query(indexes, tag="main")
                query_results[label] = [
                    {
                        "documentUrl": result.document_url,
                        "nodes": [node.to_public_dict() for node in result.nodes],
                        "totalMatches": result.total_matches,
                    }
                    for result in matched
                ]

            cookie_metadata = await cookies.list_cookies(include_values=False)
            await asyncio.sleep(0.5)
            attributed_events = events.query(limit=100)

            return {
                "connected": connected,
                "chromeStarted": not connect_only,
                "chromeLaunchMode": "external" if connect_only else "managed",
                "chromePort": port,
                "websocketUrl": websocket_url,
                "startupSeconds": round(time.time() - started_at, 3),
                "tabs": {
                    "tabA": _tab_result(tab_a, attached_a.session_id),
                    "tabB": _tab_result(tab_b, attached_b.session_id),
                },
                "domQueries": query_results,
                "cookieMetadataCount": len(cookie_metadata),
                "cookieMetadata": [
                    {
                        "name": cookie.name,
                        "domain": cookie.domain,
                        "secure": cookie.secure,
                        "httpOnly": cookie.http_only,
                    }
                    for cookie in cookie_metadata
                ],
                "eventLog": {
                    "count": len(attributed_events),
                    "methods": sorted({event.method for event in attributed_events}),
                    "targetIds": sorted({event.target_id for event in attributed_events}),
                },
            }
        finally:
            try:
                if tabs is not None:
                    try:
                        # Never close tabs belonging to the external supervisor.
                        for target_id in created_targets:
                            await tabs.close_tab(target_id)
                    finally:
                        await tabs.stop()
            finally:
                try:
                    if client is not None:
                        await client.close()
                finally:
                    if not connect_only and process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)


def _tab_result(result: Any, session_id: str) -> dict[str, Any]:
    return {
        "targetId": result.target_id,
        "success": result.success,
        "sessionId": session_id,
    }


def verify_smoke_report(report: dict[str, Any], *, require_chrome_started: bool = True) -> None:
    """Assert the public smoke contract once for CLI and tests."""
    assert report["connected"] is True
    assert report["chromeStarted"] is require_chrome_started
    if not require_chrome_started:
        assert report["chromeLaunchMode"] == "external"
    assert isinstance(report["chromePort"], int)
    assert report["websocketUrl"] is not None
    assert report["websocketUrl"].startswith("ws://127.0.0.1:")
    assert report["tabs"]["tabA"]["success"] is True
    assert report["tabs"]["tabB"]["success"] is True
    assert report["tabs"]["tabA"]["targetId"] != report["tabs"]["tabB"]["targetId"]
    assert report["tabs"]["tabA"]["sessionId"] != report["tabs"]["tabB"]["sessionId"]
    assert report["domQueries"]["tab-a"][0]["totalMatches"] >= 1
    assert report["domQueries"]["tab-b"][0]["totalMatches"] >= 1
    assert report["eventLog"]["count"] >= 1
    assert report["eventLog"]["targetIds"] == sorted(report["eventLog"]["targetIds"])
    assert {report["tabs"][name]["targetId"] for name in ("tabA", "tabB")} <= set(
        report["eventLog"]["targetIds"]
    )


def main() -> None:
    """Run the live smoke CLI."""
    args = build_parser().parse_args()
    report = asyncio.run(
        run_smoke(
            args.chrome,
            args.chrome_port,
            args.timeout,
            visible=args.visible,
            connect_only=args.connect_only,
        )
    )
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.json_report is not None:
        args.json_report.parent.mkdir(parents=True, exist_ok=True)
        args.json_report.write_text(text, encoding="utf-8")
    print(text)
    verify_smoke_report(report, require_chrome_started=not args.connect_only)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"live smoke failed: {exc}", file=sys.stderr)
        raise
