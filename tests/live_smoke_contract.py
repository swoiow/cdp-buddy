"""Reusable contract tests for the MCP live smoke harness."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from typing import Any

import pytest
from cells import json

from tests.core.fake_cdp import FakeCDPClient


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "mcp_live_smoke.py"


def _load_smoke_module() -> Any:
    spec = importlib.util.spec_from_file_location("mcp_live_smoke_under_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def smoke() -> Any:
    return _load_smoke_module()


class _RunningProcess:
    """Simulate a healthy child process until smoke cleanup stops it."""

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.waited = False

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        assert self.returncode is not None
        return self.returncode


class _ExitedProcess(_RunningProcess):
    """Simulate a Chrome process that exited before startup completed."""

    def __init__(self, returncode: int) -> None:
        super().__init__()
        self.returncode = returncode


class _ReadyDiscovery:
    """Serve a deterministic loopback browser WebSocket URL."""

    def __init__(self, origin: str, port: int) -> None:
        self.origin = origin
        self.port = port

    async def browser_web_socket_url(self) -> str:
        assert self.origin == f"http://127.0.0.1:{self.port}"
        return f"ws://127.0.0.1:{self.port}/devtools/browser/browser-1"


class _SmokeFakeCDPClient(FakeCDPClient):
    """Fake browser transport covering every live smoke command."""

    def __init__(self) -> None:
        super().__init__()
        self.closed = False
        self.ready_waiters: list[asyncio.Future[bool]] = []

    async def connect(self) -> None:
        return None

    async def send(
        self,
        method: str,
        params: Any = None,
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
                        "title": "Alpha",
                        "url": "data:text/html,<main id='tab-a'>Alpha</main>",
                    },
                    {
                        "targetId": "target-2",
                        "type": "page",
                        "title": "Beta",
                        "url": "data:text/html,<main id='tab-b'>Beta</main>",
                    },
                ]
            }
        if method == "Target.createTarget":
            url = str(call_params.get("url", ""))
            return {"targetId": "target-1" if "tab-a" in url else "target-2"}
        if method == "Page.enable":
            # Model the page lifecycle event Chrome emits after Page.enable so
            # the contract test also verifies session-to-target attribution.
            assert session_id is not None
            self.events.put_nowait(
                {
                    "sessionId": session_id,
                    "method": "Page.frameStartedLoading",
                    "params": {"frameId": "frame-1"},
                }
            )
            return {}
        if method == "Page.navigate":
            return {"frameId": "frame-1", "loaderId": "loader-1"}
        if method == "Runtime.evaluate":
            assert self.ready_waiters, "navigation completion callback was not registered"
            self.ready_waiters.pop(0).set_result(True)
            return {"result": {"type": "boolean", "value": True}}
        if method == "DOMSnapshot.captureSnapshot":
            session = session_id or ""
            if session.endswith("1"):
                return _main_snapshot("target-1", "tab-a", "Alpha")
            return _main_snapshot("target-2", "tab-b", "Beta")
        return await super().send(method, call_params, session_id=session_id)

    async def close(self) -> None:
        self.closed = True


def _main_snapshot(url: str, main_id: str, text: str) -> dict[str, Any]:
    return {
        "documents": [
            {
                "documentURL": 0,
                "title": None,
                "frameId": None,
                "layout": {},
                "nodes": {
                    "parentIndex": [-1, 0, 1],
                    "nodeType": [9, 1, 3],
                    "nodeName": [3, 4, 5],
                    "nodeValue": [-1, -1, 6],
                    "backendNodeId": [1, 2, 3],
                    "attributes": [[], [1, 2], []],
                    "isClickable": {"index": []},
                },
            }
        ],
        "strings": [url, "id", main_id, "#document", "MAIN", "#text", text],
    }


def test_chrome_command_is_sandbox_preserving_and_isolated(smoke: Any) -> None:
    command = smoke.build_chrome_command(
        "C:/Chrome/chrome.exe",
        9333,
        Path("C:/profiles/smoke"),
        visible=False,
    )

    assert command[0] == "C:/Chrome/chrome.exe"
    assert "--remote-debugging-port=9333" in command
    assert "--user-data-dir=C:\\profiles\\smoke" in command
    assert "--headless=new" in command
    assert "about:blank" in command
    assert "--in-process-gpu" in command
    assert not any("sandbox" in argument.lower() for argument in command)

    visible_command = smoke.build_chrome_command(
        "C:/Chrome/chrome.exe",
        9333,
        Path("C:/profiles/smoke"),
        visible=True,
    )
    assert "--headless=new" not in visible_command


@pytest.mark.asyncio
async def test_run_smoke_covers_tab_dom_cookie_and_event_contract(smoke: Any) -> None:
    process = _RunningProcess()
    client = _SmokeFakeCDPClient()
    client.ready_waiters = [asyncio.get_running_loop().create_future() for _ in range(2)]

    report = await smoke.run_smoke(
        "unused-chrome",
        9333,
        0.5,
        user_data_dir=Path("C:/profiles/smoke-test"),
        process=process,
        discovery_factory=lambda origin: _ReadyDiscovery(origin, 9333),
        client_factory=lambda url, timeout: client,
    )

    smoke.verify_smoke_report(report)
    assert report["connected"] is True
    assert report["websocketUrl"].startswith("ws://127.0.0.1:9333/")
    assert report["tabs"]["tabA"] == {
        "targetId": "target-1",
        "success": True,
        "sessionId": "session-1",
    }
    assert report["tabs"]["tabB"] == {
        "targetId": "target-2",
        "success": True,
        "sessionId": "session-2",
    }
    assert report["domQueries"]["tab-a"][0]["totalMatches"] == 1
    assert report["domQueries"]["tab-a"][0]["nodes"][0]["attributes"]["id"] == "tab-a"
    assert report["domQueries"]["tab-b"][0]["nodes"][0]["text"] == "Beta"
    assert report["cookieMetadataCount"] == 2
    assert report["cookieMetadata"][0]["name"] == "session"
    assert report["cookieMetadata"][0]["httpOnly"] is True
    assert "secret" not in json.dumps(report, ensure_ascii=False)
    assert report["eventLog"]["count"] == 2
    assert report["eventLog"]["methods"] == ["Page.frameStartedLoading"]
    assert report["eventLog"]["targetIds"] == ["target-1", "target-2"]
    assert client.closed is True
    assert process.terminated is True
    assert process.waited is True

    snapshot_calls = [item for item in client.commands if item[0] == "DOMSnapshot.captureSnapshot"]
    assert [item[2] for item in snapshot_calls] == ["session-1", "session-2"]


@pytest.mark.asyncio
async def test_verify_smoke_report_rejects_disconnected_report(smoke: Any) -> None:
    process = _RunningProcess()
    client = _SmokeFakeCDPClient()
    client.ready_waiters = [asyncio.get_running_loop().create_future() for _ in range(2)]

    report = await smoke.run_smoke(
        "unused-chrome",
        9334,
        0.5,
        user_data_dir=Path("C:/profiles/smoke-test"),
        process=process,
        discovery_factory=lambda origin: _ReadyDiscovery(origin, 9334),
        client_factory=lambda url, timeout: client,
    )
    report["connected"] = False

    with pytest.raises(AssertionError):
        smoke.verify_smoke_report(report)


@pytest.mark.asyncio
async def test_run_smoke_reports_chrome_exit_without_transport(smoke: Any) -> None:
    process = _ExitedProcess(returncode=-2147483645)
    client_factories: list[Any] = []

    with pytest.raises(RuntimeError, match="Chrome exited during startup"):
        await smoke.run_smoke(
            "unused-chrome",
            9335,
            0.5,
            user_data_dir=Path("C:/profiles/smoke-test"),
            process=process,
            discovery_factory=lambda origin: _ReadyDiscovery(origin, 9335),
            client_factory=lambda url, timeout: client_factories.append(object()),
        )

    assert client_factories == []
    assert process.terminated is False
    assert process.killed is False


@pytest.mark.asyncio
async def test_run_smoke_connect_only_uses_external_supervisor(smoke: Any) -> None:
    process = smoke._ExternalProcess()
    client = _SmokeFakeCDPClient()
    client.ready_waiters = [asyncio.get_running_loop().create_future() for _ in range(2)]

    report = await smoke.run_smoke(
        "unused-chrome",
        9336,
        0.5,
        user_data_dir=Path("C:/profiles/smoke-test"),
        process=process,
        discovery_factory=lambda origin: _ReadyDiscovery(origin, 9336),
        client_factory=lambda url, timeout: client,
        connect_only=True,
    )

    smoke.verify_smoke_report(report, require_chrome_started=False)
    assert report["chromeStarted"] is False
    assert report["chromeLaunchMode"] == "external"
    assert report["connected"] is True
    assert report["websocketUrl"].startswith("ws://127.0.0.1:9336/")
    assert client.closed is True
    with pytest.raises(AssertionError, match="externally launched Chrome"):
        process.terminate()
