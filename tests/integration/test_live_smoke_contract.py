"""Reusable contract tests for the MCP live smoke harness."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from cells import json

from tests.support.fake_cdp import FakeCDPClient


SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "mcp_live_smoke.py"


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
        self.navigation_states: dict[str, dict[str, Any]] = {}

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
        if method not in {
            "Target.getTargets",
            "Target.createTarget",
            "Page.enable",
            "Page.navigate",
            "Runtime.evaluate",
            "DOMSnapshot.captureSnapshot",
        }:
            return await super().send(method, call_params, session_id=session_id)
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
            assert session_id is not None
            before = self.navigation_states.get(session_id, {})
            self.navigation_states[session_id] = {
                "href": call_params["url"],
                "readyState": "complete",
                "timeOrigin": before.get("timeOrigin", 0) + 1,
            }
            return {"frameId": "frame-1", "loaderId": "loader-1"}
        if method == "Runtime.evaluate":
            assert session_id is not None
            assert "performance.timeOrigin" in call_params["expression"]
            state = self.navigation_states.get(
                session_id, {"href": "about:blank", "readyState": "complete", "timeOrigin": 0}
            )
            return {"result": {"type": "object", "value": state}}
        if method == "DOMSnapshot.captureSnapshot":
            session = session_id or ""
            if session.endswith("1"):
                return _main_snapshot("target-1", "tab-a", "Alpha")
            return _main_snapshot("target-2", "tab-b", "Beta")
        raise AssertionError(f"unhandled fake command: {method}")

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
    assert f"--user-data-dir={Path('C:/profiles/smoke')}" in command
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
    for session_id in ("session-1", "session-2"):
        navigation_calls = [
            method
            for method, _, sid in client.commands
            if sid == session_id and method in {"Runtime.evaluate", "Page.navigate"}
        ]
        assert navigation_calls == ["Runtime.evaluate", "Page.navigate", "Runtime.evaluate"]
    assert [
        params["sessionId"]
        for method, params, _ in client.commands
        if method == "Target.detachFromTarget"
    ] == ["session-1", "session-2"]


@pytest.mark.asyncio
async def test_verify_smoke_report_rejects_disconnected_report(smoke: Any) -> None:
    process = _RunningProcess()
    client = _SmokeFakeCDPClient()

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
    assert [
        params["targetId"]
        for method, params, _ in client.commands
        if method == "Target.closeTarget"
    ] == ["target-1", "target-2"]
    with pytest.raises(AssertionError, match="externally launched Chrome"):
        process.terminate()


@pytest.mark.asyncio
async def test_managed_smoke_uses_and_cleans_unique_profile(smoke, monkeypatch):
    profiles = []
    processes = []

    def launch(command, **kwargs):
        profile = Path(
            next(arg.split("=", 1)[1] for arg in command if arg.startswith("--user-data-dir="))
        )
        assert profile.is_dir()
        profiles.append(profile)
        process = _RunningProcess()
        processes.append(process)
        return process

    monkeypatch.setattr(smoke.subprocess, "Popen", launch)
    for _ in range(2):
        await smoke.run_smoke(
            "unused-chrome",
            9337,
            0.5,
            discovery_factory=lambda origin: _ReadyDiscovery(origin, 9337),
            client_factory=lambda url, timeout: _SmokeFakeCDPClient(),
        )
    assert profiles[0] != profiles[1]
    assert all(not path.exists() for path in profiles)
    assert all(process.terminated and process.waited for process in processes)
