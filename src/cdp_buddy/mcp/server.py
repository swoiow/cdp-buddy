"""MCP server layer for the browser-aware CDP capabilities."""

from __future__ import annotations

import base64
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from cdp_buddy.cdp import CDPDiscovery, CDPError, CDPWebSocketClient
from cdp_buddy.core.chrome_discovery import ChromeDiscovery
from cdp_buddy.core.cookies import CookieManager
from cdp_buddy.core.dom_query import DomQueryEngine
from cdp_buddy.core.observe import ObservationCenter
from cdp_buddy.core.page import PageDriver
from cdp_buddy.core.tabs import TabManager


LOGGER = logging.getLogger(__name__)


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


LOGGER = logging.getLogger(__name__)


class CDPBrowserSession:
    """Own browser transport and the managers exposed through MCP."""

    def __init__(self, chrome_origin: str) -> None:
        self.discovery = CDPDiscovery(chrome_origin)
        self.client: CDPWebSocketClient | None = None
        self.tabs: TabManager | None = None
        self.cookies: CookieManager | None = None
        self.observe: ObservationCenter | None = None
        self.event_log = TabEventLog()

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
    server = MCPServer(
        name="cdp-buddy",
        description="Multi-tab CDP automation with cookie management and DOM queries.",
    )

    @server.tool(
        name="find_chrome",
        description=(
            "Find local Chrome-compatible executable candidates without starting a process. "
            "Returns a suggested profile directory; creation is deferred to an explicit "
            "launch action. When the user asks where to place the profile, ask for a path "
            "only when they want a custom location. Otherwise default to "
            "~/.cdp-buddy-profile, or .cdp-buddy-profile under the current project when the "
            "home directory is not writable."
        ),
        annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    )
    async def find_chrome() -> dict[str, Any]:
        return _json(ChromeDiscovery().discover())

    @server.tool(
        name="browser_status",
        description="Return whether the MCP server is connected to Chrome.",
    )
    async def browser_status() -> dict[str, Any]:
        return {
            "connected": session.client is not None,
            "chromeOrigin": session.discovery.origin,
        }

    @server.tool(
        name="connect_browser",
        description="Connect to the Chrome browser-level CDP endpoint.",
    )
    async def connect_browser() -> dict[str, Any]:
        return await session.connect()

    @server.tool(
        name="list_tabs",
        description="List page tabs, including attachment and flat session identity.",
    )
    async def list_tabs() -> list[dict[str, Any]]:
        return [_json(tab) for tab in session.require_tabs().list_tabs()]

    @server.tool(
        name="create_tab",
        description="Create a browser tab without attaching to it.",
    )
    async def create_tab(url: str = "about:blank") -> dict[str, Any]:
        return _json(await session.require_tabs().create_tab(url=url))

    @server.tool(
        name="activate_tab",
        description="Bring one tab to the foreground by target id.",
    )
    async def activate_tab(target_id: str) -> dict[str, Any]:
        return _json(await session.require_tabs().activate_tab(target_id))

    @server.tool(
        name="close_tab",
        description="Close one tab and detach its managed session.",
    )
    async def close_tab(target_id: str) -> dict[str, Any]:
        return _json(await session.require_tabs().close_tab(target_id))

    @server.tool(
        name="attach_tab",
        description="Attach to one tab using a flat CDP session.",
    )
    async def attach_tab(target_id: str) -> dict[str, Any]:
        return _json(await session.require_tabs().attach_tab(target_id))

    @server.tool(
        name="list_tab_events",
        description="Read attributed tab events from a bounded in-memory log.",
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def list_tab_events(
        target_id: str | None = None,
        method_prefix: str | None = None,
        since_seq: int = 0,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        events = session.event_log.query(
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

    @server.tool(
        name="observe_tab",
        description=(
            "Start observing one tab by target id. Attaches the tab when needed and "
            "enables only requested domains (network, page, runtime)."
        ),
        annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    )
    async def observe_tab(
        target_id: str,
        domains: list[str],
    ) -> dict[str, Any]:
        return _json(await session.require_observe().observe_tab(target_id, domains))

    @server.tool(
        name="stop_observing_tab",
        description=(
            "Stop observing requested domains for one tab. Detaching the tab is not "
            "performed implicitly; only domains enabled by observe_tab are disabled."
        ),
        annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    )
    async def stop_observing_tab(
        target_id: str,
        domains: list[str] | None = None,
    ) -> dict[str, Any]:
        return _json(await session.require_observe().stop_observing_tab(target_id, domains))

    @server.tool(
        name="list_network_requests",
        description=(
            "Read one tab's aggregated Network.* lifecycle events as bounded request "
            "summaries. The tab must be observed with the network domain."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def list_network_requests(
        target_id: str,
        since_seq: int = 0,
        url_contains: str | None = None,
        method: str | None = None,
        status: int | None = None,
        resource_type: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        page = session.require_observe().list_network_requests(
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

    @server.tool(
        name="query_dom",
        description="Capture a DOM snapshot in one attached tab and query it.",
    )
    async def query_dom(
        session_id: str,
        tag: str | None = None,
        attribute_name: str | None = None,
        attribute_value: str | None = None,
        text_contains: str | None = None,
        clickable_only: bool = False,
        document_url: str | None = None,
    ) -> list[dict[str, Any]]:
        tabs = session.require_tabs()
        capture_method = "DOMSnapshot.captureSnapshot"
        snapshot = await tabs.send_to_tab(session_id, capture_method, session.dom.capture_params())
        indexes = session.dom.resolve_snapshot(snapshot)
        return [
            {
                "documentUrl": result.document_url,
                "title": result.title,
                "totalMatches": result.total_matches,
                "nodes": [node.to_public_dict() for node in result.nodes],
            }
            for result in session.dom.query(
                indexes,
                tag=tag,
                attribute_name=attribute_name,
                attribute_value=attribute_value,
                text_contains=text_contains,
                clickable_only=clickable_only,
                document_url=document_url,
            )
        ]

    @server.tool(
        name="search_dom",
        description=(
            "Search the live DOM of one attached tab with a CSS selector or XPath "
            "expression. Chrome evaluates the query directly; output is bounded and "
            "failures return a structured error summary."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def search_dom(
        session_id: str,
        selector: str,
        query_type: str = "css",
        limit: int = 100,
    ) -> dict[str, Any]:
        return _json(
            await session.require_page().search_dom(
                session_id,
                selector,
                query_type=query_type,
                limit=limit,
            )
        )

    @server.tool(
        name="list_links",
        description=(
            "Capture a fresh DOM snapshot in one attached tab and return a bounded "
            "list of links. Results reflect the snapshot moment only."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def list_links(
        session_id: str,
        contains: str | None = None,
        document_url: str | None = None,
    ) -> dict[str, Any]:
        tabs = session.require_tabs()
        snapshot = await tabs.send_to_tab(
            session_id,
            "DOMSnapshot.captureSnapshot",
            session.dom.capture_params(),
        )
        indexes = session.dom.resolve_snapshot(snapshot)
        result = session.dom.list_links(
            indexes,
            contains=contains,
            document_url=document_url,
        )
        return _json(result)

    @server.tool(
        name="list_forms",
        description=(
            "Capture a fresh DOM snapshot in one attached tab and return a bounded "
            "list of forms and controls. Results reflect the snapshot moment only."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def list_forms(
        session_id: str,
        document_url: str | None = None,
    ) -> dict[str, Any]:
        tabs = session.require_tabs()
        snapshot = await tabs.send_to_tab(
            session_id,
            "DOMSnapshot.captureSnapshot",
            session.dom.capture_params(),
        )
        indexes = session.dom.resolve_snapshot(snapshot)
        result = session.dom.list_forms(indexes, document_url=document_url)
        return _json(result)

    @server.tool(
        name="extract_text_summary",
        description=(
            "Capture a fresh DOM snapshot in one attached tab and return bounded "
            "document text summaries. This is not article extraction."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def extract_text_summary(
        session_id: str,
        document_url: str | None = None,
        max_length: int | None = None,
    ) -> list[dict[str, Any]]:
        tabs = session.require_tabs()
        snapshot = await tabs.send_to_tab(
            session_id,
            "DOMSnapshot.captureSnapshot",
            session.dom.capture_params(),
        )
        indexes = session.dom.resolve_snapshot(snapshot)
        return [
            _json(summary)
            for summary in session.dom.list_text_summary(
                indexes,
                document_url=document_url,
                max_length=max_length,
            )
        ]

    @server.tool(
        name="capture_accessibility_tree",
        description=(
            "Capture the full accessibility tree for one attached tab and return a "
            "depth-bounded semantic view. Results reflect the capture moment only."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def capture_accessibility_tree(
        session_id: str,
        document_url: str | None = None,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        tabs = session.require_tabs()
        dom_snapshot = await tabs.send_to_tab(
            session_id,
            "DOMSnapshot.captureSnapshot",
            session.dom.capture_params(),
        )
        indexes = session.dom.resolve_snapshot(dom_snapshot)
        selected_url = document_url
        if selected_url is None and indexes:
            selected_url = indexes[0].document_url
        if selected_url is None:
            raise CDPError("snapshot did not provide a document URL")
        ax_tree = await tabs.send_to_tab(
            session_id,
            "Accessibility.getFullAXTree",
            {},
        )
        result = session.dom.extract_accessibility_tree(
            ax_tree,
            document_url=selected_url,
            max_depth=max_depth,
        )
        return _json(result)

    @server.tool(
        name="navigate_tab",
        description="Navigate an attached tab and wait for its document to load.",
        annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    )
    async def navigate_tab(
        session_id: str,
        url: str,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        return await session.require_page().navigate(
            session_id,
            url,
            timeout=timeout,
        )

    @server.tool(
        name="evaluate_tab_script",
        description=(
            "Evaluate JavaScript in one attached tab and return its value. This "
            "executes arbitrary page JavaScript and can change page or network state."
        ),
        annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    )
    async def evaluate_tab_script(
        session_id: str,
        expression: str,
        await_promise: bool = True,
    ) -> Any:
        return _json(
            await session.require_page().evaluate_script(
                session_id,
                expression,
                await_promise=await_promise,
            )
        )

    @server.tool(
        name="wait_for_expression",
        description=("Poll a JavaScript predicate in one attached tab until it becomes truthy."),
    )
    async def wait_for_expression(
        session_id: str,
        expression: str,
        timeout: float = 10.0,
        poll_interval: float | None = None,
    ) -> Any:
        return await session.require_page().wait_for_expression(
            session_id,
            expression,
            timeout=timeout,
            poll_interval=poll_interval,
        )

    @server.tool(
        name="wait_for_selector",
        description=(
            "Poll one attached tab until a CSS selector or XPath expression "
            "matches the live DOM. Timeout returns found=false and timedOut=true."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def wait_for_selector(
        session_id: str,
        selector: str,
        query_type: str = "css",
        timeout: float = 10.0,
        poll_interval: float | None = None,
    ) -> dict[str, Any]:
        return _json(
            await session.require_page().wait_for_selector(
                session_id,
                selector,
                query_type=query_type,
                timeout=timeout,
                poll_interval=poll_interval,
            )
        )

    @server.tool(
        name="capture_screenshot",
        description="Capture a screenshot of one attached tab as base64 data.",
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def capture_screenshot(
        session_id: str,
        image_format: str = "png",
        capture_beyond_viewport: bool = True,
    ) -> dict[str, str]:
        screenshot = await session.require_page().screenshot(
            session_id,
            image_format=image_format,
            capture_beyond_viewport=capture_beyond_viewport,
        )
        return {
            "format": image_format,
            "base64": base64.b64encode(screenshot).decode("ascii"),
        }

    @server.tool(
        name="list_cookies",
        description="Return cookie metadata by default; values require include_values=true.",
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def list_cookies(
        domains: list[str] | None = None,
        include_values: bool = False,
        browser_context_id: str | None = None,
    ) -> list[dict[str, Any]]:
        cookies = await session.require_cookies().list_cookies(
            browser_context_id=browser_context_id,
            domains=domains,
            include_values=include_values,
        )
        return [_json(cookie) for cookie in cookies]

    @server.tool(
        name="set_cookies",
        description="Set validated cookies; this modifies browser login state.",
        annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    )
    async def set_cookies(
        cookies: list[dict[str, Any]],
        browser_context_id: str | None = None,
    ) -> dict[str, Any]:
        return _json(
            await session.require_cookies().set_cookies(
                cookies, browser_context_id=browser_context_id
            )
        )

    @server.tool(
        name="delete_cookies",
        description="Delete cookies only for exact domains after explicit confirmation.",
        annotations=ToolAnnotations(destructive_hint=True),
    )
    async def delete_cookies(
        domains: list[str],
        confirm: bool = False,
        names: list[str] | None = None,
        browser_context_id: str | None = None,
    ) -> dict[str, Any]:
        return _json(
            await session.require_cookies().delete_cookies(
                browser_context_id=browser_context_id,
                domains=domains,
                names=names,
                confirm=confirm,
            )
        )

    @server.tool(
        name="send_tab_command",
        description=(
            "Send a protocol command to one attached tab session. This debugging "
            "escape hatch can fully control the browser tab."
        ),
        annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    )
    async def send_tab_command(
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await session.require_tabs().send_to_tab(session_id, method, params)

    return server


async def serve(chrome_origin: str) -> None:
    """Run the MCP server on stdio and connect lazily from tools."""
    session = CDPBrowserSession(chrome_origin)
    server = create_mcp_server(session)
    try:
        await server.run("stdio")
    finally:
        await session.stop()
