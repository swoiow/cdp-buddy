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
import functools
import os
import time
import warnings
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from cells import json
from cells.log import get_logger
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from cdp_buddy import __version__
from cdp_buddy.cdp import CDPDiscovery, CDPError, CDPWebSocketClient
from cdp_buddy.core.chrome_discovery import ChromeDiscovery
from cdp_buddy.core.chrome_launcher import ChromeLauncher
from cdp_buddy.core.contracts import ConnectResult, ExpressionWaitResult
from cdp_buddy.core.cookies import CookieManager
from cdp_buddy.core.dom_query import DomQueryEngine
from cdp_buddy.core.input import InputDriver
from cdp_buddy.core.observe import ObservationCenter
from cdp_buddy.core.page import PageDriver
from cdp_buddy.core.scenario import ScenarioDriver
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
        bind: str = "loopback",
        profile_dir: str | None = None,
        headless: bool = False,
        connect: bool = False,
        extra_args: list[str] | None = None,
    ) -> dict[str, Any]:
        result = self.session.launcher.launch(
            executable=executable,
            port=port,
            bind=bind,
            profile_dir=profile_dir,
            headless=headless,
            connect=connect,
            extra_args=extra_args,
        )
        await self.session.use_chrome_origin(result.chrome_origin)
        connected = False
        if connect:
            await self.session.connect()
            connected = self.session.client is not None
            if connected and not await self.session.require_tabs().refresh():
                # Fresh headless Chrome may start with zero page targets;
                # an agent should not have to discover that by empty list.
                await self.session.require_tabs().create_tab()
        return (result).to_dict() | {"connected": connected}

    async def stop_chrome(self) -> dict[str, Any]:
        return (self.session.launcher.stop()).to_dict()

    async def find_chrome(self) -> dict[str, Any]:
        return (ChromeDiscovery().discover()).to_dict()

    async def server_info(self) -> dict[str, Any]:
        """First call for a cold agent: identity, workflow, live state."""
        status = await self.browser_status()
        return {
            "name": "cdp-buddy",
            "version": __version__,
            "toolCount": len(_TOOL_CONTRACTS),
            "identity": "target_id (from list_tabs/create_tab); "
            "attaching is automatic, there is no session_id to manage",
            "workflow": [
                "launch_chrome(connect=true) or connect_browser",
                "list_tabs / create_tab to get target_id",
                "page_digest(target_id) to observe",
                "run_steps / fill_form / click_and_wait to act",
                "extract_list to read structured data",
            ],
            "status": status,
        }

    async def browser_status(self) -> dict[str, Any]:
        session = self.session
        status: dict[str, Any] = {
            "connected": session.client is not None,
            "chromeOrigin": session.discovery.origin,
            "tabCount": 0,
            "attachedCount": 0,
            "observingTargets": [],
            "chromeVersion": None,
        }
        if session.tabs is not None:
            status["tabCount"] = len(session.tabs.list_tabs())
            status["attachedCount"] = len(session.tabs.sessions)
        if session.observe is not None:
            status["observingTargets"] = sorted(session.observe.sessions)
        if session.client is not None:
            try:
                version = await session.discovery.version()
                status["chromeVersion"] = version.get("Browser")
            except Exception:
                # Status must never fail because version probing did.
                pass
        return status

    async def connect_browser(self) -> dict[str, Any]:
        return (await self.session.connect()).to_dict()

    async def list_tabs(self) -> list[dict[str, Any]]:
        # Refresh first: a just-launched Chrome may register its first
        # page target after connect, and stale registries mislead agents.
        tabs = await self.session.require_tabs().refresh()
        return [(tab).to_dict() for tab in tabs]

    async def create_tab(self, url: str = "about:blank") -> dict[str, Any]:
        return (await self.session.require_tabs().create_tab(url=url)).to_dict()

    async def activate_tab(self, target_id: str) -> dict[str, Any]:
        return (await self.session.require_tabs().activate_tab(target_id)).to_dict()

    async def close_tab(self, target_id: str) -> dict[str, Any]:
        return (await self.session.require_tabs().close_tab(target_id)).to_dict()

    async def attach_tab(self, target_id: str) -> dict[str, Any]:
        return (await self.session.require_tabs().attach_tab(target_id)).to_dict()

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
                "method": event.method,
                # Compact projection: raw params are a token sink; the
                # summary keeps the debugging signal at bounded size.
                "summary": json.dumps(event.params, ensure_ascii=False)[:200],
                "receivedAt": event.received_at,
            }
            for event in events
        ]

    async def observe_tab(self, target_id: str, domains: list[str]) -> dict[str, Any]:
        return (await self.session.require_observe().observe_tab(target_id, domains)).to_dict()

    async def stop_observing_tab(
        self, target_id: str, domains: list[str] | None = None
    ) -> dict[str, Any]:
        return (
            await self.session.require_observe().stop_observing_tab(target_id, domains)
        ).to_dict()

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
            "requests": [(request).to_dict() for request in page.requests],
            "totalMatching": page.total_matching,
            "nextSinceSeq": page.next_since_seq,
        }

    async def query_dom(
        self,
        target_id: str,
        tag: str | None = None,
        attribute_name: str | None = None,
        attribute_value: str | None = None,
        text_contains: str | None = None,
        clickable_only: bool = False,
        document_url: str | None = None,
    ) -> list[dict[str, Any]]:
        session_id = await self.session.resolve_session(target_id)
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
        target_id: str,
        selector: str,
        query_type: str = "css",
        limit: int = 100,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_page().search_dom(
                session_id, selector, query_type=query_type, limit=limit
            )
        ).to_dict()

    async def list_links(
        self,
        target_id: str,
        contains: str | None = None,
        document_url: str | None = None,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        dom = self.session.dom
        indexes = await self._capture_dom_snapshot(session_id)
        result = dom.list_links(
            indexes,
            contains=contains,
            document_url=document_url,
        )
        return (result).to_dict()

    async def list_forms(
        self,
        target_id: str,
        document_url: str | None = None,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        dom = self.session.dom
        indexes = await self._capture_dom_snapshot(session_id)
        result = dom.list_forms(
            indexes,
            document_url=document_url,
        )
        return (result).to_dict()

    async def extract_text_summary(
        self,
        target_id: str,
        document_url: str | None = None,
        max_length: int | None = None,
    ) -> list[dict[str, Any]]:
        session_id = await self.session.resolve_session(target_id)
        dom = self.session.dom
        indexes = await self._capture_dom_snapshot(session_id)
        return [
            (summary).to_dict()
            for summary in dom.list_text_summary(
                indexes,
                document_url=document_url,
                max_length=max_length,
            )
        ]

    async def capture_accessibility_tree(
        self,
        target_id: str,
        document_url: str | None = None,
        max_depth: int = 3,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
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
        return (result).to_dict()

    async def navigate_tab(
        self,
        target_id: str,
        url: str,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return await self.session.require_page().navigate(
            session_id,
            url,
            timeout=timeout,
        )

    async def evaluate_tab_script(
        self,
        target_id: str,
        expression: str,
        await_promise: bool = True,
    ) -> Any:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_page().evaluate_script(
                session_id,
                expression,
                await_promise=await_promise,
            )
        ).to_dict()

    async def wait_for_expression(
        self,
        target_id: str,
        expression: str,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        value = await self.session.require_page().wait_for_expression(
            session_id,
            expression,
            timeout=timeout,
        )
        return ExpressionWaitResult(value=value).to_dict()

    async def wait_for_selector(
        self,
        target_id: str,
        selector: str,
        query_type: str = "css",
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_page().wait_for_selector(
                session_id,
                selector,
                query_type=query_type,
                timeout=timeout,
            )
        ).to_dict()

    async def capture_screenshot(
        self,
        target_id: str,
        image_format: str = "png",
        capture_beyond_viewport: bool = True,
    ) -> dict[str, str]:
        session_id = await self.session.resolve_session(target_id)
        screenshot = await self.session.require_page().screenshot(
            session_id,
            image_format=image_format,
            capture_beyond_viewport=capture_beyond_viewport,
        )
        return {
            "format": image_format,
            "base64": base64.b64encode(screenshot).decode("ascii"),
        }

    async def capture_pdf(
        self,
        target_id: str,
        landscape: bool = False,
        print_background: bool = True,
    ) -> dict[str, str]:
        session_id = await self.session.resolve_session(target_id)
        document = await self.session.require_page().pdf(
            session_id, landscape=landscape, print_background=print_background
        )
        return {
            "format": "pdf",
            "base64": base64.b64encode(document).decode("ascii"),
        }

    async def click_element(
        self,
        target_id: str,
        selector: str | None = None,
        query_type: str = "css",
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        click_count: int = 1,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_input().click(
                session_id,
                selector=selector,
                query_type=query_type,
                x=x,
                y=y,
                button=button,
                click_count=click_count,
            )
        ).to_dict()

    async def type_text(
        self,
        target_id: str,
        text: str,
        selector: str | None = None,
        query_type: str = "css",
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_input().type_text(
                session_id, text, selector=selector, query_type=query_type
            )
        ).to_dict()

    async def press_key(
        self,
        target_id: str,
        key: str,
        modifiers: int = 0,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_input().press_key(session_id, key, modifiers=modifiers)
        ).to_dict()

    async def scroll_tab(
        self,
        target_id: str,
        delta_x: float = 0,
        delta_y: float = 600,
        selector: str | None = None,
        query_type: str = "css",
        x: float | None = None,
        y: float | None = None,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_input().scroll(
                session_id,
                delta_x=delta_x,
                delta_y=delta_y,
                selector=selector,
                query_type=query_type,
                x=x,
                y=y,
            )
        ).to_dict()

    async def page_digest(
        self,
        target_id: str,
        max_text: int = 2000,
        max_links: int = 30,
        max_actionable: int = 30,
        observe: bool = True,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_scenario().page_digest(
                session_id,
                max_text=max_text,
                max_links=max_links,
                max_actionable=max_actionable,
                observe=observe,
            )
        ).to_dict()

    async def run_steps(
        self,
        target_id: str,
        steps: list[dict[str, Any]],
        stop_on_error: bool = True,
        digest_mode: str = "full",
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_scenario().run_steps(
                session_id,
                steps,
                stop_on_error=stop_on_error,
                digest_mode=digest_mode,
            )
        ).to_dict()

    async def fill_form(
        self,
        target_id: str,
        fields: list[dict[str, Any]],
        submit_selector: str | None = None,
        wait_selector: str | None = None,
        timeout: float = 15.0,
        verify: bool = True,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_scenario().fill_form(
                session_id,
                fields,
                submit_selector=submit_selector,
                wait_selector=wait_selector,
                timeout=timeout,
                verify=verify,
            )
        ).to_dict()

    async def click_and_wait(
        self,
        target_id: str,
        selector: str,
        query_type: str = "css",
        wait_selector: str | None = None,
        wait_expression: str | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_scenario().click_and_wait(
                session_id,
                selector=selector,
                query_type=query_type,
                wait_selector=wait_selector,
                wait_expression=wait_expression,
                timeout=timeout,
            )
        ).to_dict()

    async def extract_list(
        self,
        target_id: str,
        selector: str,
        fields: dict[str, str] | None = None,
        max_items: int = 50,
        max_text: int = 300,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
        return (
            await self.session.require_scenario().extract_list(
                session_id,
                selector=selector,
                fields=fields,
                max_items=max_items,
                max_text=max_text,
            )
        ).to_dict()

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
        return [(cookie).to_dict() for cookie in cookies]

    async def set_cookies(
        self,
        cookies: list[dict[str, Any]],
        browser_context_id: str | None = None,
    ) -> dict[str, Any]:
        return (
            await self.session.require_cookies().set_cookies(
                cookies, browser_context_id=browser_context_id
            )
        ).to_dict()

    async def delete_cookies(
        self,
        domains: list[str],
        confirm: bool = False,
        names: list[str] | None = None,
        browser_context_id: str | None = None,
    ) -> dict[str, Any]:
        return (
            await self.session.require_cookies().delete_cookies(
                browser_context_id=browser_context_id,
                domains=domains,
                names=names,
                confirm=confirm,
            )
        ).to_dict()

    async def send_tab_command(
        self,
        target_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session_id = await self.session.resolve_session(target_id)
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
        "server_info",
        (
            "Call first: product identity, the target_id identity model "
            "(attaching is automatic), the recommended workflow, and live "
            "connection state."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "launch_chrome",
        (
            "Start a dedicated Chrome process for CDP and wait for /json/version. "
            "port=None requests a free dynamic port; an integer pins it. "
            "bind=loopback (default) or bind=all for 0.0.0.0, which exposes CDP "
            "to the network and requires explicit user approval. extra_args are "
            "passed to Chrome verbatim (e.g. --no-sandbox in containers). "
            "The default profile directory is ~/cdp-buddy/cdp-buddy-profile. "
            "Ask the user for a path only when they request a custom profile."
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
            "~/cdp-buddy/cdp-buddy-profile, or .cdp-buddy-profile under the current project when the "
            "home directory is not writable."
        ),
        ToolAnnotations(read_only_hint=True, idempotent_hint=True),
    ),
    ("browser_status", "Return whether the MCP server is connected to Chrome.", None),
    ("connect_browser", "Connect to the Chrome browser-level CDP endpoint.", None),
    ("list_tabs", "List page tabs; targetId is the identity every other tool takes.", None),
    ("create_tab", "Create a browser tab and return its targetId.", None),
    ("activate_tab", "Bring one tab to the foreground by target id.", None),
    ("close_tab", "Close one tab and detach its managed session.", None),
    (
        "attach_tab",
        "Attach to one tab explicitly; normally unnecessary, tools attach automatically.",
        None,
    ),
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
    (
        "query_dom",
        "Capture a DOM snapshot and query by tag/attribute/text filters. Prefer search_dom when you already have a CSS/XPath selector.",
        None,
    ),
    (
        "search_dom",
        (
            "Search the live DOM of one tab (by target_id) with a CSS selector or XPath "
            "expression. Chrome evaluates the query directly; output is bounded and "
            "failures return a structured error summary."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "list_links",
        (
            "Capture a fresh DOM snapshot in one tab (by target_id) and return a bounded "
            "list of links. Results reflect the snapshot moment only."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "list_forms",
        (
            "Capture a fresh DOM snapshot in one tab (by target_id) and return a bounded "
            "list of forms and controls. Results reflect the snapshot moment only."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "extract_text_summary",
        (
            "Capture a fresh DOM snapshot in one tab (by target_id) and return bounded "
            "document text summaries. This is not article extraction."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "capture_accessibility_tree",
        (
            "Capture the full accessibility tree for one tab (by target_id) and return a "
            "depth-bounded semantic view. Results reflect the capture moment only."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "navigate_tab",
        "Navigate a tab (by target_id) and wait for its document to load.",
        ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    ),
    (
        "evaluate_tab_script",
        (
            "Evaluate JavaScript in one tab (by target_id) and return its value. This "
            "executes arbitrary page JavaScript and can change page or network state."
        ),
        ToolAnnotations(destructive_hint=False, idempotent_hint=False),
    ),
    (
        "wait_for_expression",
        "Poll a JavaScript predicate in one tab (by target_id) until it becomes truthy.",
        None,
    ),
    (
        "wait_for_selector",
        (
            "Poll one tab (by target_id) until a CSS selector or XPath expression "
            "matches the live DOM. Timeout returns found=false and timedOut=true."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "capture_screenshot",
        "Capture a screenshot of one tab (by target_id) as base64 data.",
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "capture_pdf",
        "Print one tab (by target_id) to PDF and return it as base64 data.",
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "click_element",
        (
            "Trusted mouse click on one tab (by target_id): pass a CSS selector or "
            "XPath (query_type) to click the element center after scrolling it "
            "into view, or x/y viewport coordinates. Input-domain events are "
            "trusted, unlike synthetic JavaScript events."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "type_text",
        (
            "Insert text as trusted input on one tab (by target_id). With selector, "
            "the element is clicked/focused first; without, text goes to the "
            "currently focused element."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "press_key",
        (
            "Press one key on one tab (by target_id): Enter, Tab, Escape, Backspace, "
            "Delete, arrows, Home/End, PageUp/PageDown, Space, or a single "
            "character. modifiers is a bitmask: Alt=1, Ctrl=2, Meta=4, Shift=8."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "scroll_tab",
        (
            "Wheel-scroll one tab (by target_id) by delta_x/delta_y at a selector, "
            "an x/y point, or the viewport center by default."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "page_digest",
        (
            "One bounded observation of a tab: url, title, readyState, text "
            "excerpt, visible links, forms with field selectors, and clickable "
            "elements with ready-to-use selectors, iframe summary, and (when "
            "observing) console issues plus failed requests. observe=true "
            "(default) auto-enables network/runtime/log observation. "
            "Prefer this over chaining "
            "extract_text_summary/list_links/list_forms/search_dom."
        ),
        ToolAnnotations(read_only_hint=True),
    ),
    (
        "run_steps",
        (
            "Execute an action sequence server-side in one call and return "
            "compact per-step results plus a final page digest (digest_mode "
            "full|diff|none; diff returns only what changed). Steps are "
            "objects with action navigate|click|type|press|scroll|"
            "wait_selector|wait_expression|wait_network_idle and the fields "
            "that action needs "
            "(url, selector, query_type, text, key, modifiers, delta_x, "
            "delta_y, expression, timeout in seconds). Unknown actions or "
            "keys are rejected. Use this instead of one tool call per action."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "fill_form",
        (
            "Replace form values in one call: fields is a list of "
            "{selector, value, query_type?} (CSS or XPath; text inputs, textarea, "
            "single select and scalar inputs). verify=true (default) checks all "
            "actual values together before optional submit_selector; mismatch "
            "raises and prevents submission. verify=false skips the check and "
            "returns verified=false. wait_selector waits for the consequence; "
            "returns filled selectors, verified, submitted and one bounded digest."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "click_and_wait",
        (
            "Click a selector, wait for wait_selector and/or wait_expression, "
            "and return step results plus a bounded digest of the result page."
        ),
        ToolAnnotations(read_only_hint=False, idempotent_hint=False),
    ),
    (
        "extract_list",
        (
            "Extract repeated elements (table rows, cards, list items) as "
            "structured data in one call. fields maps output names to "
            "sub-selectors inside each item; a sub-selector ending in @attr "
            'reads that attribute (e.g. "a@href"). Without fields each item '
            "is text plus href when present."
        ),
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
            "Send a protocol command to one tab (by target_id) session. This debugging "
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

    def __init__(
        self,
        chrome_origin: str | None = None,
        *,
        allow_remote_origin: bool = False,
    ) -> None:
        self.launcher = ChromeLauncher()
        origin = chrome_origin or "http://127.0.0.1:9222"
        parsed = urlparse(origin)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.port is None
        ) and not allow_remote_origin:
            raise CDPError(
                "Chrome CDP origin must be loopback http://127.0.0.1:<port> or "
                "http://localhost:<port> unless remote origins are explicitly allowed"
            )
        self.discovery = CDPDiscovery(origin)
        self.client: CDPWebSocketClient | None = None
        self.tabs: TabManager | None = None
        self.cookies: CookieManager | None = None
        self.observe: ObservationCenter | None = None
        self.dom: DomQueryEngine | None = None
        self.page: PageDriver | None = None
        self.input: InputDriver | None = None
        self.scenario: ScenarioDriver | None = None
        self.event_log = TabEventLog()

    async def use_chrome_origin(self, chrome_origin: str) -> None:
        """Point this session at a newly selected Chrome CDP endpoint."""
        if self.client is not None and self.discovery.origin == chrome_origin:
            return
        await self.stop()
        self.discovery = CDPDiscovery(chrome_origin)

    async def connect(self) -> ConnectResult:
        """Connect to the browser endpoint and start tab routing."""
        if self.client is not None:
            return ConnectResult(connected=True, reused=True, chrome_origin=self.discovery.origin)
        websocket_url = await self.discovery.browser_web_socket_url()
        client = CDPWebSocketClient(websocket_url)
        await client.connect()
        tabs = TabManager(client)
        try:
            self.event_log = TabEventLog()
            tabs.on_event(self._record_tab_event)
            await tabs.start()
        except BaseException:
            await client.close()
            raise
        self.client = client
        self.tabs = tabs
        self.cookies = CookieManager(client, tabs=tabs)
        self.observe = ObservationCenter(tabs)
        self.dom = DomQueryEngine()
        self.page = PageDriver(tabs)
        self.input = InputDriver(tabs)
        self.scenario = ScenarioDriver(tabs, self.page, self.input, self.observe)
        return ConnectResult(connected=True, reused=False, chrome_origin=self.discovery.origin)

    async def stop(self) -> None:
        """Stop routing and close the browser WebSocket."""
        try:
            if self.tabs is not None:
                if self.observe is not None:
                    await self.observe.stop()
                await self.tabs.stop()
        finally:
            self.tabs = None
            if self.client is not None:
                await self.client.close()
                self.client = None
        self.cookies = None
        self.observe = None
        self.dom = None
        self.page = None
        self.input = None
        self.scenario = None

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

    async def resolve_session(self, target_id: str) -> str:
        """Resolve the one public identity (target_id) to a live session.

        Tool surface speaks target_id only; attaching is server-side
        bookkeeping the agent should not have to sequence by hand.
        """
        attached = await self.require_tabs().attach_tab(target_id)
        if attached.session_id is None:
            raise CDPError(f"attach did not return a session id for {target_id}")
        return attached.session_id

    def require_input(self) -> InputDriver:
        """Return the active input driver."""
        if self.tabs is None or self.input is None:
            raise CDPError("browser session is not started")
        return self.input

    def require_scenario(self) -> ScenarioDriver:
        """Return the active scenario driver."""
        if self.tabs is None or self.scenario is None:
            raise CDPError("browser session is not started")
        return self.scenario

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


def create_mcp_server(session: CDPBrowserSession) -> MCPServer:
    """Create an MCP server with semantic, non-protocol tools."""
    emit_development_gate_notice()
    server = MCPServer(
        name="cdp-buddy",
        version=__version__,
        description="Multi-tab CDP automation with cookie management and DOM queries.",
    )
    tools = CDPBuddyTools(session)

    for tool_name, description, tool_annotations in _TOOL_CONTRACTS:
        handler = getattr(tools, tool_name)

        @functools.wraps(handler)
        async def run_with_structured_errors(*args, _handler=handler, _name=tool_name, **kwargs):
            try:
                return await _handler(*args, **kwargs)
            except CDPError as exc:
                # SDK prefixes anticipated ToolError text with the tool name.
                raise ToolError(str(exc)) from exc

        server.tool(
            name=tool_name,
            description=description,
            annotations=tool_annotations,
        )(run_with_structured_errors)
    return server


async def run_server(server: MCPServer, session: CDPBrowserSession) -> None:
    """Run stdio and always close the browser session."""
    try:
        await server.run_stdio_async()
    finally:
        await session.stop()


def serve(
    chrome_origin: str | None = None,
    *,
    allow_remote_origin: bool | None = None,
) -> None:
    """Run the MCP server on stdio; Chrome launch and connection remain lazy."""
    if allow_remote_origin is None:
        raw_flag = os.getenv("CDP_BUDDY_ALLOW_REMOTE_CDP_ORIGIN", "")
        allow_remote_origin = raw_flag.strip().lower() in {"1", "true", "yes", "on"}
    session = CDPBrowserSession(chrome_origin, allow_remote_origin=allow_remote_origin)
    server = create_mcp_server(session)
    asyncio.run(run_server(server, session))
