"""Tests for the MCP server layer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from cells import json
from mcp.server.mcpserver.exceptions import ToolError

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.chrome_discovery import ChromeDiscovery
from cdp_buddy.core.chrome_launcher import ChromeLauncher
from cdp_buddy.core.contracts import (
    ConnectResult,
    ContractDTO,
    ObservationCommandResult,
    TabSummary,
)
from cdp_buddy.core.dom_query import DomQueryEngine, DomQuerySettings
from cdp_buddy.mcp.server import (
    CDPBrowserSession,
    TabEventLog,
    TabEventLogSettings,
    create_mcp_server,
    serve,
)
from tests.core.fake_cdp import FakeCDPClient


class SessionStub:
    """Expose fake managers for direct tool invocation."""

    def __init__(self) -> None:
        client = FakeCDPClient()
        self.client = client
        self.tabs = _TabManagerStub(client)
        self.cookies = _CookieManagerStub(client)
        self.dom = _DomStub()
        self.page = _PageDriverStub(self.tabs)
        self.observe = _ObserveStub()
        self.discovery = _DiscoveryStub()
        self.event_log = TabEventLog()
        self.launcher = _ChromeLauncherStub()

    def require_tabs(self) -> _TabManagerStub:
        return self.tabs

    async def resolve_session(self, target_id: str) -> str:
        return "session-1"

    def require_cookies(self) -> _CookieManagerStub:
        return self.cookies

    def require_page(self) -> _PageDriverStub:
        return self.page

    def require_observe(self) -> _ObserveStub:
        return self.observe

    async def use_chrome_origin(self, chrome_origin: str) -> None:
        self.discovery = _DiscoveryStub(chrome_origin)

    async def connect(self) -> ConnectResult:
        return ConnectResult(connected=True, reused=False, chrome_origin=self.discovery.origin)


class _DiscoveryStub:
    def __init__(self, origin: str = "http://127.0.0.1:9222") -> None:
        self.origin = origin


class _ChromeLauncherStub:
    def __init__(self) -> None:
        self.launch_calls: list[dict[str, Any]] = []
        self.launch_result: Any = None

    def launch(
        self,
        *,
        executable: str | None,
        port: int | None,
        bind: str,
        profile_dir: str | None,
        headless: bool,
        connect: bool,
        extra_args: list[str] | None,
    ) -> Any:
        result = _LaunchResultStub(
            port=port if isinstance(port, int) else 9345,
            host=ChromeLauncher._select_bind_host(bind),
        )
        self.launch_calls.append(
            {
                "executable": executable,
                "port": port,
                "bind": bind,
                "profile_dir": profile_dir,
                "headless": headless,
                "connect": connect,
                "extra_args": extra_args,
            }
        )
        self.launch_result = result
        return result


class ChromeDiscoveryForTest(ChromeDiscovery):
    def __init__(self, home: str) -> None:
        super().__init__(home=home)
        self._test_home = home

    def _suggested_profile_dir(self) -> str:
        return f"{self._test_home}/.cdp-buddy-profile"


@dataclass(frozen=True, slots=True)
class _LaunchResultStub(ContractDTO):
    port: int
    executable: str = "C:/chrome/chrome.exe"
    profile_dir: str = "C:/Users/user/.cdp-buddy-profile"
    host: str = "127.0.0.1"
    chrome_origin: str = "http://127.0.0.1:9345"
    dynamic_port: bool = True
    headless: bool = False
    pid: int = 4242


class _TabManagerStub:
    def __init__(self, client: FakeCDPClient) -> None:
        self.client = client
        self.commands: list[tuple[str, dict[str, Any], str | None]] = []
        self.sessions: dict[str, str] = {}

    async def refresh(self) -> list[TabSummary]:
        return self.list_tabs()

    async def create_tab(self, url: str = "about:blank") -> Any:
        return TabSummary(target_id="target-1", type="page", title="", url=url, attached=False)

    def list_tabs(self) -> list[TabSummary]:
        return [
            TabSummary(
                target_id="target-1",
                type="page",
                title="Example",
                url="https://example.test",
                attached=False,
                session_id=None,
            )
        ]

    async def send_to_tab(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.commands.append((method, dict(params or {}), session_id))
        if method == "DOMSnapshot.captureSnapshot":
            return {
                "documents": [
                    {
                        "documentURL": 0,
                        "title": 1,
                        "nodes": {
                            "parentIndex": [-1, 0, 1],
                            "nodeType": [1, 1, 3],
                            "nodeName": [2, 3, 4],
                            "backendNodeId": [10, 11, 12],
                            "attributes": [[], [2, 5], []],
                            "nodeValue": [-1, -1, 6],
                            "isClickable": {"index": [1]},
                        },
                        "layout": {},
                    }
                ],
                "strings": [
                    "https://example.test",
                    "Example",
                    "#document",
                    "a",
                    "text",
                    "https://link.test",
                    "Link text",
                ],
            }
        if method == "Accessibility.getFullAXTree":
            return {"nodes": []}
        return {}


class _CookieManagerStub:
    def __init__(self, client: FakeCDPClient) -> None:
        self.client = client

    async def list_cookies(
        self,
        *,
        browser_context_id: str | None,
        domains: list[str] | None,
        include_values: bool,
    ) -> list[dict[str, Any]]:
        result = await self.client.send("Storage.getCookies", {})
        cookies = result["cookies"]
        if domains:
            cookies = [cookie for cookie in cookies if cookie["domain"] in domains]
        return [
            {
                "name": cookie["name"],
                "domain": cookie["domain"],
                "value": cookie["value"],
            }
            if include_values
            else {"name": cookie["name"], "domain": cookie["domain"]}
            for cookie in cookies
        ]


class _PageDriverStub:
    def __init__(self, tabs: _TabManagerStub) -> None:
        self.tabs = tabs

    async def navigate(self, session_id: str, url: str, *, timeout: float) -> dict[str, Any]:
        return await self.tabs.send_to_tab(
            session_id,
            "Page.navigate",
            {"url": url, "timeout": timeout},
        )

    async def evaluate(self, session_id: str, expression: str, *, await_promise: bool) -> Any:
        result = await self.tabs.send_to_tab(
            session_id,
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": await_promise},
        )
        if expression == "1 + 1":
            return 2
        return result.get("result", {}).get("value")

    async def evaluate_script(
        self,
        session_id: str,
        expression: str,
        *,
        await_promise: bool,
    ) -> Any:
        return _ScriptEvaluationResultStub(
            value=await self.evaluate(session_id, expression, await_promise=await_promise)
        )

    async def wait_for_expression(
        self,
        session_id: str,
        expression: str,
        *,
        timeout: float,
        poll_interval: float | None = None,
    ) -> Any:
        return await self.evaluate(
            session_id,
            expression,
            await_promise=False,
        )

    async def wait_for_selector(
        self,
        session_id: str,
        selector: str,
        *,
        query_type: str,
        timeout: float,
        poll_interval: float | None = None,
    ) -> Any:
        return _SelectorWaitResultStub(
            found=True,
            selector=selector,
            engine=query_type,
            match_count=1,
        )

    async def screenshot(
        self,
        session_id: str,
        *,
        image_format: str,
        capture_beyond_viewport: bool,
    ) -> bytes:
        await self.tabs.send_to_tab(
            session_id,
            "Page.captureScreenshot",
            {
                "format": image_format,
                "captureBeyondViewport": capture_beyond_viewport,
            },
        )
        return b"screenshot"

    async def search_dom(
        self,
        session_id: str,
        selector: str,
        *,
        query_type: str,
        limit: int,
    ) -> Any:
        await self.tabs.send_to_tab(
            session_id,
            "Runtime.evaluate",
            {"expression": selector},
        )
        return _SearchResultStub(
            selector=selector,
            engine=query_type,
            nodes=(_SearchNodeStub(index=0, tag_name="a", href="https://link.test"),),
            total_matches=1,
        )


class _DomStub:
    def capture_params(self) -> dict[str, Any]:
        return {"computedStyles": [], "includeDOMRects": True}

    def resolve_snapshot(self, snapshot: dict[str, Any]) -> list[Any]:
        return [_SnapshotIndexStub()]

    def query(self, indexes: list[Any], **filters: Any) -> list[Any]:
        indexes[0]
        return [
            _QueryResult(
                document_url="https://example.test",
                title="Example",
                total_matches=1,
                nodes=(
                    _QueryNode(
                        node_index=1,
                        node_name="a",
                        attributes={"href": "https://link.test"},
                        clickable=True,
                    ),
                ),
            )
        ]

    def list_links(self, indexes: list[Any], **filters: Any) -> Any:
        indexes[0]
        return _SemanticResult(
            items=(_LinkStub(),),
            total_matches=1,
            document_urls=("https://example.test",),
        )

    def list_forms(self, indexes: list[Any], **filters: Any) -> Any:
        indexes[0]
        return _SemanticResult(
            items=(_FormStub(),),
            total_matches=1,
            document_urls=("https://example.test",),
        )

    def list_text_summary(self, indexes: list[Any], **filters: Any) -> list[Any]:
        indexes[0]
        return [
            _TextSummaryStub(
                document_url="https://example.test",
                title="Example",
                text="Example text",
                total_text_length=12,
            )
        ]

    def extract_accessibility_tree(
        self,
        snapshot: dict[str, Any],
        *,
        document_url: str,
        max_depth: int,
    ) -> Any:
        snapshot["nodes"]
        return _A11yResultStub(
            document_url=document_url,
            nodes=(_A11yNodeStub(node_id="root", role="RootWebArea"),),
            total_nodes=1,
        )


class _ObserveStub:
    sessions: dict[str, Any] = {}

    async def observe_tab(self, target_id: str, domains: list[str]) -> Any:
        return ObservationCommandResult(
            target_id=target_id,
            domains=tuple(domains),
            action="started",
            success=True,
        )

    async def stop_observing_tab(
        self,
        target_id: str,
        domains: list[str] | None = None,
    ) -> Any:
        return ObservationCommandResult(
            target_id=target_id,
            domains=tuple(domains or ()),
            action="stopped",
            success=True,
        )

    def list_network_requests(
        self,
        target_id: str,
        *,
        since_seq: int,
        url_contains: str | None,
        method: str | None,
        status: int | None,
        resource_type: str | None,
        limit: int | None,
    ) -> Any:
        return _NetworkPageStub(
            requests=(_NetworkRequestStub("request-1", target_id, 1, 3),),
            total_matching=1,
            next_since_seq=3,
        )


@dataclass(frozen=True, slots=True)
class _NetworkRequestStub(ContractDTO):
    request_id: str
    target_id: str
    first_seq: int
    last_seq: int


@dataclass(frozen=True, slots=True)
class _NetworkPageStub(ContractDTO):
    requests: tuple[_NetworkRequestStub, ...]
    total_matching: int
    next_since_seq: int | None


@dataclass(frozen=True, slots=True)
class _LinkStub(ContractDTO):
    node_index: int = 1
    href: str = "https://link.test"
    text: str | None = "Link text"
    clickable: bool = True
    target: str | None = None
    rel: str | None = None
    document_url: str = "https://example.test"


@dataclass(frozen=True, slots=True)
class _FormStub(ContractDTO):
    node_index: int = 2
    action: str | None = "https://example.test/submit"
    method: str = "post"
    fields: tuple[Any, ...] = ()
    document_url: str = "https://example.test"


@dataclass(frozen=True, slots=True)
class _SemanticResult(ContractDTO):
    items: tuple[Any, ...]
    total_matches: int
    document_urls: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _SnapshotIndexStub(ContractDTO):
    document_url: str = "https://example.test"
    title: str | None = "Example"


@dataclass(frozen=True, slots=True)
class _TextSummaryStub(ContractDTO):
    document_url: str
    title: str | None
    text: str
    total_text_length: int


@dataclass(frozen=True, slots=True)
class _A11yNodeStub(ContractDTO):
    node_id: str
    role: str
    name: str | None = None
    value: str | None = None
    description: str | None = None
    clickable: bool = False
    focusable: bool = False
    children: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _A11yResultStub(ContractDTO):
    document_url: str
    nodes: tuple[_A11yNodeStub, ...]
    total_nodes: int


@dataclass(frozen=True, slots=True)
class _SearchNodeStub(ContractDTO):
    index: int
    tag_name: str
    id: str = ""
    class_name: str = ""
    text: str = ""
    href: str = ""
    type: str = ""
    value: str = ""
    name: str = ""


@dataclass(frozen=True, slots=True)
class _SearchResultStub(ContractDTO):
    selector: str
    engine: str
    nodes: tuple[_SearchNodeStub, ...]
    total_matches: int


@dataclass(frozen=True, slots=True)
class _ScriptEvaluationResultStub(ContractDTO):
    value: Any = None
    error: Any = None


@dataclass(frozen=True, slots=True)
class _SelectorWaitResultStub(ContractDTO):
    found: bool
    selector: str
    engine: str
    match_count: int
    timed_out: bool = False
    error: Any = None


@dataclass(frozen=True, slots=True)
class _QueryNode:
    node_index: int
    node_name: str
    attributes: dict[str, str]
    clickable: bool

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "nodeIndex": self.node_index,
            "nodeName": self.node_name,
            "attributes": self.attributes,
            "clickable": self.clickable,
        }


@dataclass(frozen=True, slots=True)
class _QueryResult:
    document_url: str
    title: str
    total_matches: int
    nodes: tuple[_QueryNode, ...]


@pytest.mark.asyncio
async def test_mcp_tools_list_contract() -> None:
    server = create_mcp_server(SessionStub())
    tools = await server.list_tools()

    assert [tool.name for tool in tools] == [
        "server_info",
        "launch_chrome",
        "stop_chrome",
        "find_chrome",
        "browser_status",
        "connect_browser",
        "list_tabs",
        "create_tab",
        "activate_tab",
        "close_tab",
        "attach_tab",
        "list_tab_events",
        "observe_tab",
        "stop_observing_tab",
        "list_network_requests",
        "query_dom",
        "search_dom",
        "list_links",
        "list_forms",
        "extract_text_summary",
        "capture_accessibility_tree",
        "navigate_tab",
        "evaluate_tab_script",
        "wait_for_expression",
        "wait_for_selector",
        "capture_screenshot",
        "capture_pdf",
        "click_element",
        "type_text",
        "press_key",
        "scroll_tab",
        "page_digest",
        "run_steps",
        "fill_form",
        "click_and_wait",
        "extract_list",
        "list_cookies",
        "set_cookies",
        "delete_cookies",
        "send_tab_command",
    ]


@pytest.mark.asyncio
async def test_mcp_launch_chrome_uses_dynamic_port_and_updates_origin() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    result = await server.call_tool(
        "launch_chrome",
        {
            "port": None,
            "profile_dir": None,
            "headless": True,
            "connect": True,
        },
    )
    status = json.loads((await server.call_tool("browser_status", {})).content[0].text)

    assert session.launcher.launch_calls == [
        {
            "executable": None,
            "port": None,
            "bind": "loopback",
            "profile_dir": None,
            "headless": True,
            "connect": True,
            "extra_args": None,
        }
    ]
    assert session.discovery.origin == "http://127.0.0.1:9345"
    assert status["chromeOrigin"] == "http://127.0.0.1:9345"
    parsed = json.loads(result.content[0].text)
    assert parsed["port"] == 9345
    assert parsed["dynamicPort"] is True
    assert parsed["chromeOrigin"] == "http://127.0.0.1:9345"
    assert parsed["connected"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bind", "expected_host"),
    [
        ("loopback", "127.0.0.1"),
        ("all", "0.0.0.0"),
    ],
)
async def test_mcp_launch_chrome_bind_host_is_loopback_unless_explicitly_approved(
    bind: str,
    expected_host: str,
) -> None:
    session = SessionStub()
    server = create_mcp_server(session)
    await server.call_tool("launch_chrome", {"bind": bind})

    assert session.launcher.launch_calls[-1]["bind"] == bind
    assert session.launcher.launch_result.host == expected_host


@pytest.mark.asyncio
async def test_mcp_find_chrome_returns_local_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(
        "cdp_buddy.core.chrome_discovery.shutil.which",
        lambda name: f"/usr/bin/{name}" if name == "google-chrome" else None,
    )
    monkeypatch.setattr(
        "cdp_buddy.mcp.server.ChromeDiscovery",
        lambda: ChromeDiscoveryForTest("/home/user"),
    )
    monkeypatch.setattr(
        "cdp_buddy.core.chrome_discovery.os.access",
        lambda path, mode: str(path) == "/home/user",
    )
    server = create_mcp_server(SessionStub())

    result = await server.call_tool("find_chrome", {})

    parsed = json.loads(result.content[0].text)
    assert parsed["platform"] == "linux"
    assert parsed["selected"] == "/usr/bin/google-chrome"
    assert parsed["suggestedProfileDir"] == "/home/user/.cdp-buddy-profile"
    assert parsed["candidates"][0] == {
        "path": "/usr/bin/google-chrome",
        "source": "path",
        "executable": True,
    }
    assert {"path": "chromium", "source": "path", "executable": False} in parsed["candidates"]


@pytest.mark.asyncio
async def test_mcp_observation_tools_delegate_to_core() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    started = await server.call_tool(
        "observe_tab",
        {"target_id": "target-1", "domains": ["network", "page"]},
    )
    stopped = await server.call_tool(
        "stop_observing_tab",
        {"target_id": "target-1", "domains": ["network"]},
    )
    network = await server.call_tool(
        "list_network_requests",
        {
            "target_id": "target-1",
            "since_seq": 0,
            "url_contains": "example",
            "method": "GET",
            "status": 200,
            "resource_type": "document",
            "limit": 20,
        },
    )

    assert json.loads(started.content[0].text) == {
        "targetId": "target-1",
        "domains": ["network", "page"],
        "action": "started",
        "success": True,
    }
    assert json.loads(stopped.content[0].text) == {
        "targetId": "target-1",
        "domains": ["network"],
        "action": "stopped",
        "success": True,
    }
    assert json.loads(network.content[0].text) == {
        "requests": [
            {
                "requestId": "request-1",
                "targetId": "target-1",
                "firstSeq": 1,
                "lastSeq": 3,
            }
        ],
        "totalMatching": 1,
        "nextSinceSeq": 3,
    }


@pytest.mark.asyncio
async def test_mcp_query_dom_uses_snapshot_only() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    result = await server.call_tool("query_dom", {"target_id": "session-1"})

    assert session.tabs.commands == [
        ("DOMSnapshot.captureSnapshot", session.dom.capture_params(), "session-1")
    ]
    parsed = json.loads(result.content[0].text)
    assert parsed == {
        "documentUrl": "https://example.test",
        "title": "Example",
        "totalMatches": 1,
        "nodes": [
            {
                "nodeIndex": 1,
                "nodeName": "a",
                "attributes": {"href": "https://link.test"},
                "clickable": True,
            }
        ],
    }


@pytest.mark.asyncio
async def test_mcp_dom_semantic_tools_use_snapshot_only() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    links = await server.call_tool(
        "list_links",
        {"target_id": "session-1", "contains": "link"},
    )
    forms = await server.call_tool("list_forms", {"target_id": "session-1"})

    assert session.tabs.commands[-2] == (
        "DOMSnapshot.captureSnapshot",
        session.dom.capture_params(),
        "session-1",
    )
    assert session.tabs.commands[-1] == (
        "DOMSnapshot.captureSnapshot",
        session.dom.capture_params(),
        "session-1",
    )
    assert json.loads(links.content[0].text) == {
        "items": [
            {
                "nodeIndex": 1,
                "href": "https://link.test",
                "text": "Link text",
                "clickable": True,
                "target": None,
                "rel": None,
                "documentUrl": "https://example.test",
            }
        ],
        "totalMatches": 1,
        "documentUrls": ["https://example.test"],
    }
    assert json.loads(forms.content[0].text)["totalMatches"] == 1


@pytest.mark.asyncio
async def test_mcp_dom_text_and_a11y_tools_use_structured_contracts() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    text = await server.call_tool(
        "extract_text_summary",
        {"target_id": "session-1", "max_length": 12},
    )
    a11y = await server.call_tool(
        "capture_accessibility_tree",
        {"target_id": "session-1", "max_depth": 2},
    )

    assert session.tabs.commands[-2] == (
        "DOMSnapshot.captureSnapshot",
        session.dom.capture_params(),
        "session-1",
    )
    assert session.tabs.commands[-1] == (
        "Accessibility.getFullAXTree",
        {},
        "session-1",
    )
    assert json.loads(text.content[0].text) == {
        "documentUrl": "https://example.test",
        "title": "Example",
        "text": "Example text",
        "totalTextLength": 12,
    }
    assert json.loads(a11y.content[0].text) == {
        "documentUrl": "https://example.test",
        "nodes": [
            {
                "nodeId": "root",
                "role": "RootWebArea",
                "name": None,
                "value": None,
                "description": None,
                "clickable": False,
                "focusable": False,
                "children": [],
            }
        ],
        "totalNodes": 1,
    }


@pytest.mark.asyncio
async def test_mcp_search_dom_delegates_to_page_driver() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    result = await server.call_tool(
        "search_dom",
        {
            "target_id": "session-1",
            "selector": "a.link",
            "query_type": "css",
            "limit": 20,
        },
    )

    assert session.tabs.commands[-1] == (
        "Runtime.evaluate",
        {"expression": "a.link"},
        "session-1",
    )
    parsed = json.loads(result.content[0].text)
    assert parsed == {
        "selector": "a.link",
        "engine": "css",
        "nodes": [
            {
                "index": 0,
                "tagName": "a",
                "id": "",
                "className": "",
                "text": "",
                "href": "https://link.test",
                "type": "",
                "value": "",
                "name": "",
            }
        ],
        "totalMatches": 1,
    }


@pytest.mark.asyncio
async def test_mcp_browser_status_defaults_to_disconnected() -> None:
    session = CDPBrowserSession("http://127.0.0.1:9222")
    server = create_mcp_server(session)

    result = await server.call_tool("browser_status", {})

    parsed = json.loads(result.content[0].text)
    assert parsed == {
        "connected": False,
        "chromeOrigin": "http://127.0.0.1:9222",
        "tabCount": 0,
        "attachedCount": 0,
        "observingTargets": [],
        "chromeVersion": None,
    }


@pytest.mark.asyncio
async def test_mcp_page_tools_call_page_driver() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    await server.call_tool(
        "navigate_tab",
        {"target_id": "session-1", "url": "https://example.test/", "timeout": 3},
    )
    await server.call_tool(
        "evaluate_tab_script",
        {"target_id": "session-1", "expression": "1 + 1", "await_promise": False},
    )
    await server.call_tool(
        "wait_for_expression",
        {"target_id": "session-1", "expression": "true", "timeout": 1},
    )
    selector = await server.call_tool(
        "wait_for_selector",
        {
            "target_id": "session-1",
            "selector": "a.link",
            "query_type": "css",
            "timeout": 1,
        },
    )
    screenshot = await server.call_tool(
        "capture_screenshot",
        {"target_id": "session-1", "image_format": "png"},
    )

    assert session.tabs.commands == [
        ("Page.navigate", {"url": "https://example.test/", "timeout": 3}, "session-1"),
        (
            "Runtime.evaluate",
            {"expression": "1 + 1", "awaitPromise": False},
            "session-1",
        ),
        ("Runtime.evaluate", {"expression": "true", "awaitPromise": False}, "session-1"),
        (
            "Page.captureScreenshot",
            {"format": "png", "captureBeyondViewport": True},
            "session-1",
        ),
    ]
    parsed = json.loads(screenshot.content[0].text)
    assert parsed == {
        "format": "png",
        "base64": "c2NyZWVuc2hvdA==",
    }
    assert json.loads(selector.content[0].text) == {
        "found": True,
        "selector": "a.link",
        "engine": "css",
        "matchCount": 1,
        "timedOut": False,
        "error": None,
    }


@pytest.mark.asyncio
async def test_mcp_evaluate_tab_script_returns_structured_result() -> None:
    session = SessionStub()
    server = create_mcp_server(session)

    result = await server.call_tool(
        "evaluate_tab_script",
        {"target_id": "session-1", "expression": "1 + 1", "await_promise": False},
    )

    assert json.loads(result.content[0].text) == {
        "value": 2,
        "error": None,
    }


@pytest.mark.asyncio
async def test_mcp_cdp_errors_are_surfaced_as_tool_errors() -> None:
    class _FailingSession(SessionStub):
        def require_tabs(self) -> Any:
            raise CDPError("browser session is not started")

    server = create_mcp_server(_FailingSession())

    with pytest.raises(ToolError) as raised:
        await server.call_tool("list_tabs", {})

    # MCPServer converts this raised ToolError to an is_error result and
    # returns its text, including the anticipated CDP failure detail.
    assert str(raised.value) == ("Error executing tool list_tabs: browser session is not started")


def test_serve_rejects_remote_cdp_origin_without_explicit_allow_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CDP_BUDDY_ALLOW_REMOTE_CDP_ORIGIN", raising=False)

    with pytest.raises(CDPError, match="loopback"):
        serve("http://192.168.1.20:9222")


def test_serve_accepts_remote_cdp_origin_only_with_explicit_allow_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CDP_BUDDY_ALLOW_REMOTE_CDP_ORIGIN", "1")
    constructed: list[str] = []
    real_session = CDPBrowserSession
    servers: list[Any] = []

    def recording_session(origin: str | None = None, **kwargs: Any) -> Any:
        constructed.append(f"{origin}:{kwargs}")
        return real_session()

    async def recording_run_server(server: Any, session: Any) -> None:
        servers.append(server)

    monkeypatch.setattr(
        "cdp_buddy.mcp.server.CDPBrowserSession",
        recording_session,
    )
    monkeypatch.setattr(
        "cdp_buddy.mcp.server.run_server",
        recording_run_server,
    )

    serve("http://192.168.1.20:9222")

    assert constructed == [
        "http://192.168.1.20:9222:{'allow_remote_origin': True}",
    ]
    assert servers


@pytest.mark.asyncio
async def test_tab_event_log_records_filters_and_bounds() -> None:
    log = TabEventLog(TabEventLogSettings(capacity=3, max_returned_events=2))
    for index in range(1, 6):
        log.record(_FakeTabEvent(f"target-{index % 2}", f"Network.event-{index}"))

    assert [event.seq for event in log.query()] == [3, 4]
    assert [event.seq for event in log.query(target_id="target-0")] == [4]
    assert [event.seq for event in log.query(method_prefix="Network.event")] == [3, 4]
    assert [event.seq for event in log.query(since_seq=4, limit=1)] == [5]


@pytest.mark.asyncio
async def test_dom_text_uses_text_limit_not_node_limit() -> None:
    engine = DomQueryEngine(DomQuerySettings(max_result_nodes=5, max_text_length=8))
    assert engine._bounded_text("1234567890") == "12345678"


@dataclass(frozen=True, slots=True)
class _FakeTabEvent:
    target_id: str
    method: str
    session_id: str = "session-1"
    params: dict[str, Any] = None  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_server_info_reports_distribution_version_or_unknown(monkeypatch) -> None:
    from importlib import metadata

    session = CDPBrowserSession("http://127.0.0.1:9222")
    server = create_mcp_server(session)
    monkeypatch.setattr(metadata, "version", lambda name: "0.7.1")
    info = json.loads((await server.call_tool("server_info", {})).content[0].text)
    assert info["version"] == "0.7.1"
    assert info["toolCount"] == 40
    assert info["status"]["connected"] is False

    def missing(name):
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    info = json.loads((await server.call_tool("server_info", {})).content[0].text)
    assert info["version"] == "unknown"


@pytest.mark.asyncio
async def test_resolve_session_delegates_to_tab_manager_for_reuse() -> None:
    from cdp_buddy.core.tabs import TabManager

    session = CDPBrowserSession("http://127.0.0.1:9222")
    client = FakeCDPClient()
    session.tabs = TabManager(client)
    await session.tabs.start()
    try:
        assert await session.resolve_session("target-1") == "session-1"
        assert await session.resolve_session("target-1") == "session-1"
        assert sum(cmd[0] == "Target.attachToTarget" for cmd in client.commands) == 1
    finally:
        await session.tabs.stop()
