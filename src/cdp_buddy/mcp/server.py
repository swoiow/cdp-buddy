"""MCP server layer for the browser-aware CDP capabilities.

@AI: MCP backend decision (Ricky, 2026-12-04) — this layer migrates to Bee
ASGI's native MCP (``beeapi.mcp``); the official MCP SDK is NOT kept as a
second track. This module still imports the official SDK only until the
migration wave lands; do not add new official-SDK-only features here.

@AI/HUMAN: Two development gates are OPEN and unhandled. They are also
raised at runtime via :class:`DevelopmentGateWarning` (see
``DEVELOPMENT_GATES`` below) so they cannot be silently forgotten:
1. Client interop — the MCP client actually in use has not yet been
   verified against a Bee HTTP endpoint. Bee native MCP is HTTP-only
   (no stdio) and speaks wire revision 2026-07-28 only, with no
   2025-11-25 initialize/session compatibility.
2. Screenshot result shape — Bee tool results currently support text and
   structured JSON only, with no generic rich-media content. How a
   screenshot (image bytes) is returned to the client is undecided.
Remove a gate from ``DEVELOPMENT_GATES`` only when it is actually closed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import warnings
from collections import deque
from dataclasses import dataclass
from typing import Any

from cells.log import get_logger
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from cdp_buddy.cdp import CDPDiscovery, CDPError, CDPWebSocketClient
from cdp_buddy.core.chrome_discovery import ChromeDiscovery
from cdp_buddy.core.chrome_launcher import ChromeLauncher
from cdp_buddy.core.cookies import CookieManager
from cdp_buddy.core.dom_query import DomQueryEngine
from cdp_buddy.core.observe import ObservationCenter
from cdp_buddy.core.page import PageDriver
from cdp_buddy.core.tabs import TabManager


class DevelopmentGateWarning(UserWarning):
    """Raised at runtime while a development gate in this module is open."""


# @AI/HUMAN: Open development gates for the Bee ASGI MCP migration. Keep in
# sync with the module header; closing a gate means removing its entry here
# AND its header paragraph in the same change.
DEVELOPMENT_GATES: tuple[str, ...] = (
    "client-interop: the MCP client in use is not yet verified against a "
    "Bee HTTP endpoint (Bee native MCP is HTTP-only, wire 2026-07-28, no "
    "stdio, no 2025-11-25 session compatibility)",
    "screenshot-result-shape: Bee tool results support text and structured "
    "JSON only; the shape for returning screenshot image bytes is undecided",
)


def emit_development_gate_notice() -> None:
    """Surface every open development gate as a warning and a log line."""

    if not DEVELOPMENT_GATES:
        return
    message = "cdp-buddy MCP development gates open: " + "; ".join(DEVELOPMENT_GATES)
    warnings.warn(message, DevelopmentGateWarning, stacklevel=2)
    get_logger("cdp_buddy.mcp.server").warning(message)


class CDPBuddyTools:
    """Semantic MCP handlers bound to one browser session.

    Handler methods are module/class level. Registration still happens in
    ``create_mcp_server`` through the MCP SDK tool decorator.
    """

    def __init__(self, session: CDPBrowserSession) -> None:
        self.session = session

    async def launch_chrome(
        self,
        executable: str | None = None,
        port: int | None = None,
        profile_dir: str | None = None,
        headless: bool = False,
        connect: bool = False,
    ) -> dict[str, Any]:
        result = self.session.launcher.launch(
            executable=executable,
            port=port,
            profile_dir=profile_dir,
            headless=headless,
            connect=connect,
        )
        await self.session.use_chrome_origin(result.chrome_origin)
        connected = False
        if connect:
            await self.session.connect()
            connected = self.session.client is not None
        return _json(result) | {"connected": connected}

    async def stop_chrome(self) -> dict[str, Any]:
        return self.session.launcher.stop()

    async def find_chrome(self) -> dict[str, Any]:
        return _json(ChromeDiscovery().discover())

    async def browser_status(self) -> dict[str, Any]:
        return {
            "connected": self.session.client is not None,
            "chromeOrigin": self.session.discovery.origin,
        }

    async def connect_browser(self) -> dict[str, Any]:
        return await self.session.connect()

    async def list_tabs(self) -> list[dict[str, Any]]:
        return [_json(tab) for tab in self.session.require_tabs().list_tabs()]

    async def create_tab(self, url: str = "about:blank") -> dict[str, Any]:
        return _json(await self.session.require_tabs().create_tab(url=url))

    async def activate_tab(self, target_id: str) -> dict[str, Any]:
        return _json(await self.session.require_tabs().activate_tab(target_id))

    async def close_tab(self, target_id: str) -> dict[str, Any]:
        return _json(await self.session.require_tabs().close_tab(target_id))

    async def attach_tab(self, target_id: str) -> dict[str, Any]:
        return _json(await self.session.require_tabs().attach_tab(target_id))

    async def list_tab_events(
        self,
        target_id: str | None = None,
        method_prefix: str | None = None,
        since_seq: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        events = self.session.event_log.query(
            target_id=target_id,
            method_prefix=method_prefix,
            since_seq=since_seq,
            limit=limit,
        )
        return [
            {
                "seq": event.seq,
                "targetId": event.target_id,
                "sessionId": event.session_id,
                "method": event.method,
                "params": event.params,
                "receivedAt": event.received_at,
            }
            for event in events
        ]

    async def observe_tab(self, target_id: str, domains: list[str]) -> dict[str, Any]:
        return _json(await self.session.require_observe().observe_tab(target_id, domains))

    async def stop_observing_tab(
        self, target_id: str, domains: list[str] | None = None
    ) -> dict[str, Any]:
        return _json(await self.session.require_observe().stop_observing_tab(target_id, domains))

    async def list_network_requests(
        self,
        target_id: str,
        since_seq: int = 0,
        url_contains: str | None = None,
        method: str | None = None,
        status: int | None = None,
        resource_type: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        page = self.session.require_observe().list_network_requests(
            target_id,
            since_seq=since_seq,
            url_contains=url_contains,
            method=method,
            status=status,
            resource_type=resource_type,
            limit=limit,
        )
        return {
            "requests": [_json(request) for request in page.requests],
            "totalMatching": page.total_matching,
            "nextSinceSeq": page.next_since_seq,
        }

    async def query_dom(
        self,
        session_id: str,
        tag: str | None = None,
        attribute_name: str | None = None,
        attribute_value: str | None = None,
        text_contains: str | None = None,
        clickable_only: bool = False,
        document_url: str | None = None,
    ) -> list[dict[str, Any]]:
        tabs = self.session.require_tabs()
        dom = self.session.dom
        snapshot = await tabs.send_to_tab(
            session_id, "DOMSnapshot.captureSnapshot", dom.capture_params()
        )
        indexes = dom.resolve_snapshot(snapshot)
        results = dom.query(
            indexes,
            tag=tag,
            attribute_name=attribute_name,
            attribute_value=attribute_value,
            text_contains=text_contains,
            clickable_only=clickable_only,
            document_url=document_url,
        )
        return [
            {
                "documentUrl": result.document_url,
                "title": result.title,
                "totalMatches": result.total_matches,
                "nodes": [node.to_public_dict() for node in result.nodes],
            }
            for result in results
        ]

    async def search_dom(
        self,
        session_id: str,
        selector: str,
        query_type: str = "css",
        limit: int = 100,
    ) -> dict[str, Any]:
        return _json(
            await self.session.require_page().search_dom(
                session_id, selector, query_type=query_type, limit=limit
            )
        )

    async def list_links(
        self,
        session_id: str,
        contains: str | None = None,
        document_url: str | None = None,
    ) -> dict[str, Any]:
        dom = self.session.dom
        indexes = await self._capture_dom_snapshot(session_id)
        result = dom.list_links(
            indexes,
            contains=contains,
            document_url=document_url,
        )
        return _json(result)

    async def list_forms(
        self,
        session_id: str,
        document_url: str | None = None,
    ) -> dict[str, Any]:
        dom = self.session.dom
        indexes = await self._capture_dom_snapshot(session_id)
        result = dom.list_forms(
            indexes,
            document_url=document_url,
        )
        return _json(result)

    async def extract_text_summary(
        self,
        session_id: str,
        document_url: str | None = None,
        max_length: int | None = None,
    ) -> list[dict[str, Any]]:
        dom = self.session.dom
        indexes = await self._capture_dom_snapshot(session_id)
        return [
            _json(summary)
            for summary in dom.list_text_summary(
                indexes,
                document_url=document_url,
                max_length=max_length,
            )
        ]

    async def capture_accessibility_tree(
        self,
        session_id: str,
        document_url: str | None = None,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        tabs = self.session.require_tabs()
        dom = self.session.dom
        indexes = await self._capture_dom_snapshot(session_id)
        selected_url = document_url
        if selected_url is None and indexes:
            selected_url = indexes[0].document_url
        if selected_url is None:
            raise CDPError("snapshot did not provide a document URL")
        ax_tree = await tabs.send_to_tab(session_id, "Accessibility.getFullAXTree", {})
        result = dom.extract_accessibility_tree(
            ax_tree,
            document_url=selected_url,
            max_depth=max_depth,
        )
        return _json(result)

    async def navigate_tab(
        self,
        session_id: str,
        url: str,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return await self.session.require_page().navigate(
            session_id,
            url,
            timeout=timeout,
        )

    async def evaluate_tab_script(
        self,
        session_id: str,
        expression: str,
        await_promise: bool = True,
    ) -> Any:
        return _json(
            await self.session.require_page().evaluate_script(
                session_id,
                expression,
                await_promise=await_promise,
            )
        )

    async def wait_for_expression(
        self,
        session_id: str,
        expression: str,
        timeout: float = 10.0,
        poll_interval: float | None = None,
    ) -> Any:
        return await self.session.require_page().wait_for_expression(
            session_id,
            expression,
            timeout=timeout,
            poll_interval=poll_interval,
        )

    async def wait_for_selector(
        self,
        session_id: str,
        selector: str,
        query_type: str = "css",
        timeout: float = 10.0,
        poll_interval: float | None = None,
    ) -> dict[str, Any]:
        return _json(
            await self.session.require_page().wait_for_selector(
                session_id,
                selector,
                query_type=query_type,
                timeout=timeout,
                poll_interval=poll_interval,
            )
        )

    async def capture_screenshot(
        self,
        session_id: str,
        image_format: str = "png",
        capture_beyond_viewport: bool = True,
    ) -> dict[str, str]:
        screenshot = await self.session.require_page().screenshot(
            session_id,
            image_format=image_format,
            capture_beyond_viewport=capture_beyond_viewport,
        )
        return {
            "format": image_format,
            "base64": base64.b64encode(screenshot).decode("ascii"),
        }

    async def list_cookies(
        self,
        domains: list[str] | None = None,
        include_values: bool = False,
        browser_context_id: str | None = None,
    ) -> list[dict[str, Any]]:
        cookies = await self.session.require_cookies().list_cookies(
            browser_context_id=browser_context_id,
            domains=domains,
            include_values=include_values,
        )
        return [_json(cookie) for cookie in cookies]

    async def set_cookies(
        self,
        cookies: list[dict[str, Any]],
        browser_context_id: str | None = None,
    ) -> dict[str, Any]:
        return _json(
            await self.session.require_cookies().set_cookies(
                cookies, browser_context_id=browser_context_id
            )
        )

    async def delete_cookies(
        self,
        domains: list[str],
        confirm: bool = False,
        names: list[str] | None = None,
        browser_context_id: str | None = None,
    ) -> dict[str, Any]:
        return _json(
            await self.session.require_cookies().delete_cookies(
                browser_context_id=browser_context_id,
                domains=domains,
                names=names,
                confirm=confirm,
            )
        )

    async def send_tab_command(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self.session.require_tabs().send_to_tab(session_id, method, params)

    async def _capture_dom_snapshot(self, session_id: str) -> list[Any]:
        tabs = self.session.require_tabs()
        dom = self.session.dom
        snapshot = await tabs.send_to_tab(
            session_id,
            "DOMSnapshot.captureSnapshot",
            dom.capture_params(),
        )
        return dom.resolve_snapshot(snapshot)


_TOOL_CONTRACTS: tuple[tuple[str, str, ToolAnnotations], ...] = (
    (
        "launch_chrome",
        (
            "Start a dedicated Chrome process for CDP and wait for /json/version. "
            "port=None requests a free dynamic port at launch time; an integer pins "
            "the debugging port. The default profile directory is "
            "~/.cdp-buddy-profile, falling back to .cdp-buddy-profile in the "
            "project directory when home is not writable. Ask the user for a path "
            "only when they request a custom profile location."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "stop_chrome",
        (
            "Stop the Chrome process launched by launch_chrome. This never stops "
            "Chrome instances that were not launched by this MCP server."
        ),
        ToolAnnotations(destructive_hint=True, idempotent_hint=True),
    ),
    (
        "find_chrome",
        (
            "Find local Chrome-compatible executable candidates without starting a process. "
            "Returns a suggested profile directory; creation is deferred to an explicit "
            "launch action. When the user asks where to place the profile, ask for a path "
            "only when they want a custom location. Otherwise default to "
            "~/.cdp-buddy-profile, or .cdp-buddy-profile under the current project when the "
            "home directory is not writable."
        ),
        ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    ),
    ("browser_status", "Return whether the MCP server is connected to Chrome.", None),
    ("connect_browser", "Connect to the Chrome browser-level CDP endpoint.", None),
    ("list_tabs", "List page tabs, including attachment and flat session identity.", None),
    ("create_tab", "Create a browser tab without attaching to it.", None),
    ("activate_tab", "Bring one tab to the foreground by target id.", None),
    ("close_tab", "Close one tab and detach its managed session.", None),
    ("attach_tab", "Attach to one tab using a flat CDP session.", None),
    (
        "list_tab_events",
        "Read attributed tab events from a bounded in-memory log.",
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "observe_tab",
        (
            "Start observing one tab by target id. Attaches the tab when needed and "
            "enables only requested domains (network, page, runtime)."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    ),
    (
        "stop_observing_tab",
        (
            "Stop observing requested domains for one tab. Detaching the tab is not "
            "performed implicitly; only domains enabled by observe_tab are disabled."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "list_network_requests",
        (
            "Read one tab's aggregated Network.* lifecycle events as bounded request "
            "summaries. The tab must be observed with the network domain."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    ("query_dom", "Capture a DOM snapshot in one attached tab and query it.", None),
    (
        "search_dom",
        (
            "Search the live DOM of one attached tab with a CSS selector or XPath "
            "expression. Chrome evaluates the query directly; output is bounded and "
            "failures return a structured error summary."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "list_links",
        (
            "Capture a fresh DOM snapshot in one attached tab and return a bounded "
            "list of links. Results reflect the snapshot moment only."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "list_forms",
        (
            "Capture a fresh DOM snapshot in one attached tab and return a bounded "
            "list of forms and controls. Results reflect the snapshot moment only."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "extract_text_summary",
        (
            "Capture a fresh DOM snapshot in one attached tab and return bounded "
            "document text summaries. This is not article extraction."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "capture_accessibility_tree",
        (
            "Capture the full accessibility tree for one attached tab and return a "
            "depth-bounded semantic view. Results reflect the capture moment only."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "navigate_tab",
        "Navigate an attached tab and wait for its document to load.",
        ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    ),
    (
        "evaluate_tab_script",
        (
            "Evaluate JavaScript in one attached tab and return its value. This "
            "executes arbitrary page JavaScript and can change page or network state."
        ),
        ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    ),
    (
        "wait_for_expression",
        "Poll a JavaScript predicate in one attached tab until it becomes truthy.",
        None,
    ),
    (
        "wait_for_selector",
        (
            "Poll one attached tab until a CSS selector or XPath expression "
            "matches the live DOM. Timeout returns found=false and timedOut=true."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "capture_screenshot",
        "Capture a screenshot of one attached tab as base64 data.",
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "list_cookies",
        "Return cookie metadata by default; values require include_values=true.",
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "set_cookies",
        "Set validated cookies; this modifies browser login state.",
        ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    ),
    (
        "delete_cookies",
        "Delete cookies only for exact domains after explicit confirmation.",
        ToolAnnotations(destructive_hint=True),
    ),
    (
        "send_tab_command",
        (
            "Send a protocol command to one attached tab session. This debugging "
            "escape hatch can fully control the browser tab."
        ),
        ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    ),
)


LOGGER = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class RecordedTabEvent:
    """A tab-attributed CDP event retained for bounded MCP polling."""

    seq: int
    target_id: str
    session_id: str
    method: str
    params: dict[str, Any]
    received_at: float


@dataclass(frozen=True, slots=True)
class TabEventLogSettings:
    """Limits for the in-memory tab event log."""

    capacity: int = 500
    max_returned_events: int = 100


class TabEventLog:
    """Keep a bounded, sequential log of attributed tab events."""

    def __init__(self, settings: TabEventLogSettings | None = None) -> None:
        self.settings = settings or TabEventLogSettings()
        self._events: deque[RecordedTabEvent] = deque(maxlen=self.settings.capacity)
        self._next_seq = 1

    def record(self, event: Any) -> RecordedTabEvent | None:
        """Record one TabEvent and return its public representation."""
        recorded = RecordedTabEvent(
            seq=self._next_seq,
            target_id=event.target_id,
            session_id=event.session_id,
            method=event.method,
            params=event.params,
            received_at=time.time(),
        )
        self._next_seq += 1
        self._events.append(recorded)
        return recorded

    def query(
        self,
        *,
        target_id: str | None = None,
        method_prefix: str | None = None,
        since_seq: int = 0,
        limit: int | None = None,
    ) -> list[RecordedTabEvent]:
        """Return events matching the filters in sequence order."""
        max_returned = self.settings.max_returned_events
        effective_limit = max_returned if limit is None else min(limit, max_returned)
        effective_limit = max(effective_limit, 0)
        prefix = method_prefix.lower() if method_prefix else None
        return [
            event
            for event in self._events
            if event.seq > since_seq
            and (target_id is None or event.target_id == target_id)
            and (prefix is None or event.method.lower().startswith(prefix))
        ][:effective_limit]


LOGGER = get_logger(__name__)


class CDPBrowserSession:
    """Own browser transport and the managers exposed through MCP."""

    def __init__(self, chrome_origin: str | None = None) -> None:
        self.launcher = ChromeLauncher()
        self.discovery = CDPDiscovery(chrome_origin or "http://127.0.0.1:9222")
        self.client: CDPWebSocketClient | None = None
        self.tabs: TabManager | None = None
        self.cookies: CookieManager | None = None
        self.observe: ObservationCenter | None = None
        self.dom: DomQueryEngine | None = None
        self.page: PageDriver | None = None
        self.event_log = TabEventLog()

    async def use_chrome_origin(self, chrome_origin: str) -> None:
        """Point this session at a newly selected Chrome CDP endpoint."""
        if self.client is not None and self.discovery.origin == chrome_origin:
            return
        await self.stop()
        self.discovery = CDPDiscovery(chrome_origin)

    async def connect(self) -> dict[str, Any]:
        """Connect to the browser endpoint and start tab routing."""
        if self.client is not None:
            return {"connected": True, "reused": True, "chromeOrigin": self.discovery.origin}
        websocket_url = await self.discovery.browser_web_socket_url()
        self.client = CDPWebSocketClient(websocket_url)
        await self.client.connect()
        self.tabs = TabManager(self.client)
        self.cookies = CookieManager(self.client)
        self.observe = ObservationCenter(self.tabs)
        self.dom = DomQueryEngine()
        self.page = PageDriver(self.tabs)
        self.tabs.on_event(self._record_tab_event)
        await self.tabs.start()
        return {"connected": True, "reused": False, "chromeOrigin": self.discovery.origin}

    async def stop(self) -> None:
        """Stop routing and close the browser WebSocket."""
        if self.tabs is not None:
            if self.observe is not None:
                await self.observe.stop()
            await self.tabs.stop()
            self.tabs = None
        if self.client is not None:
            await self.client.close()
            self.client = None
        self.cookies = None
        self.observe = None
        self.dom = None
        self.page = None

    def require_tabs(self) -> TabManager:
        """Return the active tab manager."""
        if self.tabs is None:
            raise CDPError("browser session is not started")
        return self.tabs

    def require_cookies(self) -> CookieManager:
        """Return the active cookie manager."""
        if self.cookies is None:
            raise CDPError("browser session is not started")
        return self.cookies

    def require_page(self) -> PageDriver:
        """Return the active page driver."""
        if self.tabs is None or self.page is None:
            raise CDPError("browser session is not started")
        return self.page

    def require_observe(self) -> ObservationCenter:
        """Return the active observation center."""
        if self.observe is None:
            raise CDPError("browser session is not started")
        return self.observe

    def require_client(self) -> CDPWebSocketClient:
        """Return the active browser WebSocket client."""
        if self.client is None:
            raise CDPError("browser session is not started")
        return self.client

    def _record_tab_event(self, event: Any) -> None:
        self.event_log.record(event)


def _json(value: Any) -> dict[str, Any]:
    """Convert one public dataclass into its upper-layer dictionary."""
    return json.loads(json.dumps(value, default=_serialize_dataclass))


def _snake_to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.title() for part in tail)


def _serialize_dataclass(value: Any) -> dict[str, Any] | list[Any] | None:
    if hasattr(value, "__dataclass_fields__"):
        return {
            _snake_to_camel(name): getattr(value, name)
            for name in value.__dataclass_fields__
            if name != "metadata"
        }
    if isinstance(value, (list, tuple)):
        return list(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def create_mcp_server(session: CDPBrowserSession) -> MCPServer:
    """Create an MCP server with semantic, non-protocol tools."""
    emit_development_gate_notice()
    server = MCPServer(
        name="cdp-buddy",
        description="Multi-tab CDP automation with cookie management and DOM queries.",
    )
    tools = CDPBuddyTools(session)

    for tool_name, description, annotations in _TOOL_CONTRACTS:
        server.tool(
            name=tool_name,
            description=description,
            annotations=annotations,
        )(getattr(tools, tool_name))
    return server


async def run_server(server: MCPServer, session: CDPBrowserSession) -> None:
    """Run stdio and always close the browser session."""
    try:
        await server.run_stdio_async()
    finally:
        await session.stop()


def serve(chrome_origin: str) -> None:
    """Run the MCP server on stdio; Chrome launch and connection remain lazy."""
    session = CDPBrowserSession()
    if chrome_origin:
        session.discovery = CDPDiscovery(chrome_origin)
    server = create_mcp_server(session)
    asyncio.run(run_server(server, session))
