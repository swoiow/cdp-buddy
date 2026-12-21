"""Generic page-level CDP composition primitives.

This module deliberately contains no product or UI-test business logic. It
only wraps common Page/Runtime commands behind small, reusable operations for
an already attached tab session.
"""

from __future__ import annotations

import asyncio
import base64
import math
from typing import Any

from cells import json

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.contracts import (
    DomSearchError,
    DomSearchNode,
    DomSearchResult,
    ScriptEvaluationResult,
    ScriptExceptionSummary,
    ScriptStackFrame,
    SelectorWaitResult,
)
from cdp_buddy.core.tabs import TabManager
from cdp_buddy.tracing import traced


class PageDriverError(CDPError):
    """Raised when a page-level operation cannot complete."""


class PageDriver:
    """Compose generic page commands over one attached tab session."""

    def __init__(
        self,
        tabs: TabManager,
        *,
        command_timeout: float = 20.0,
        poll_interval: float = 0.1,
    ) -> None:
        self.tabs = tabs
        self.command_timeout = command_timeout

        self.min_poll_interval = 0.01
        self.min_wait_timeout = 0.01
        self.max_wait_timeout = 60.0
        self.max_screenshot_bytes = 5 * 1024 * 1024
        self.allowed_screenshot_formats = frozenset({"jpeg", "png", "webp"})
        self.default_poll_interval = self._validate_poll_contract(
            self.max_wait_timeout,
            poll_interval,
        )

    # Probe returns href + readyState + timeOrigin so navigate can tell the
    # new document apart from the old one still reporting "complete".
    _NAVIGATION_PROBE = (
        "({href: location.href, readyState: document.readyState,"
        " timeOrigin: performance.timeOrigin})"
    )

    @traced
    async def navigate(
        self,
        session_id: str,
        url: str,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Navigate a tab and wait until the new document has loaded.

        ``timeout`` is in seconds (0.01-60). A Page.navigate ``errorText``
        (e.g. net::ERR_NAME_NOT_RESOLVED) raises instead of reporting
        success against the previous page.
        """
        self._validate_poll_contract(timeout, None)
        await self.tabs.send_to_tab(session_id, "Page.enable", {})
        before = await self._navigation_state(session_id)
        result = await self.tabs.send_to_tab(
            session_id,
            "Page.navigate",
            {"url": url},
        )
        error_text = result.get("errorText")
        if error_text:
            raise PageDriverError(f"navigation to {url} failed: {error_text}")
        deadline = asyncio.get_running_loop().time() + timeout
        last_state: dict[str, Any] | None = None
        while asyncio.get_running_loop().time() < deadline:
            last_state = await self._navigation_state(session_id)
            if last_state is not None and last_state.get("readyState") == "complete":
                moved = before is None or (
                    last_state.get("href") != before.get("href")
                    or last_state.get("timeOrigin") != before.get("timeOrigin")
                )
                if moved:
                    return result
            await asyncio.sleep(self.default_poll_interval)
        raise PageDriverError(
            f"navigation to {url} did not complete within {timeout} seconds"
            f" (last state: {last_state})"
        )

    async def _navigation_state(self, session_id: str) -> dict[str, Any] | None:
        try:
            value = await self.evaluate(session_id, self._NAVIGATION_PROBE, await_promise=False)
        except PageDriverError:
            # Execution context is torn down mid-navigation; that is a
            # transition signal, not a failure.
            return None
        return value if isinstance(value, dict) else None

    @traced
    async def evaluate(
        self,
        session_id: str,
        expression: str,
        *,
        await_promise: bool = True,
        return_by_value: bool = True,
    ) -> Any:
        """Evaluate JavaScript and return its by-value result."""
        result = await self.evaluate_script(
            session_id,
            expression,
            await_promise=await_promise,
            return_by_value=return_by_value,
        )
        if result.error is not None:
            raise PageDriverError(result.error.message)
        return result.value

    @traced
    async def evaluate_script(
        self,
        session_id: str,
        expression: str,
        *,
        await_promise: bool = True,
        return_by_value: bool = True,
    ) -> ScriptEvaluationResult:
        """Evaluate JavaScript and return a structured result."""
        result = await self.tabs.send_to_tab(
            session_id,
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": await_promise,
                "returnByValue": return_by_value,
            },
        )
        details = result.get("exceptionDetails")
        if details:
            return ScriptEvaluationResult(
                value=None,
                error=self._summarize_exception_details(details),
            )
        return ScriptEvaluationResult(value=result.get("result", {}).get("value"))

    @staticmethod
    def _summarize_exception_details(details: dict[str, Any]) -> ScriptExceptionSummary:
        exception = details.get("exception") or {}
        raw_stack = details.get("stackTrace") or exception.get("stackTrace") or {}
        raw_frames = raw_stack.get("callFrames", [])
        frames = tuple(
            ScriptStackFrame(
                function_name=str(frame.get("functionName", "")),
                url=str(frame.get("url", "")),
                line_number=int(frame.get("lineNumber", 0)),
                column_number=int(frame.get("columnNumber", 0)),
            )
            for frame in raw_frames[:10]
            if isinstance(frame, dict)
        )
        return ScriptExceptionSummary(
            message=str(
                exception.get("description")
                or exception.get("value")
                or details.get("text")
                or "evaluation failed"
            )[:1000],
            exception_type=(
                str(exception.get("className") or exception.get("type"))
                if exception.get("className") or exception.get("type")
                else None
            ),
            line_number=(
                int(details["lineNumber"]) if details.get("lineNumber") is not None else None
            ),
            column_number=(
                int(details["columnNumber"]) if details.get("columnNumber") is not None else None
            ),
            url=str(details["url"]) if details.get("url") else None,
            stack_frames=frames,
        )

    @traced
    async def search_dom(
        self,
        session_id: str,
        selector: str,
        *,
        query_type: str = "css",
        limit: int = 100,
    ) -> DomSearchResult:
        """Search the live DOM with a CSS selector or XPath expression.

        The query executes in the page through document.querySelectorAll or
        document.evaluate, so Chrome remains the only DOM truth source. Failed
        searches return a structured error DTO instead of an exception.
        """
        if not selector:
            raise PageDriverError("DOM search selector must not be empty")
        if query_type not in {"css", "xpath"}:
            raise PageDriverError("DOM search query_type must be 'css' or 'xpath'")
        if limit <= 0 or limit > 500:
            raise PageDriverError("DOM search limit must be between 1 and 500")

        expression = self._build_dom_search_expression(selector, query_type, limit)
        try:
            response = await self.tabs.send_to_tab(
                session_id,
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "awaitPromise": False,
                    "returnByValue": True,
                },
            )
        except CDPError as exc:
            return DomSearchResult(
                selector=selector,
                engine=query_type,
                total_matches=0,
                error=DomSearchError(
                    stage="execute-search",
                    message=str(exc),
                    cdp_code=getattr(exc, "code", None),
                    cdp_data=getattr(exc, "data", None),
                ),
            )

        details = response.get("exceptionDetails")
        if details:
            exception = details.get("exception", {})
            return DomSearchResult(
                selector=selector,
                engine=query_type,
                total_matches=0,
                error=DomSearchError(
                    stage="evaluate-expression",
                    message=str(
                        exception.get("description")
                        or details.get("text")
                        or "selector expression failed"
                    ),
                    exception_type=str(exception.get("className") or exception.get("type") or ""),
                ),
            )

        value = response.get("result", {}).get("value")
        if not isinstance(value, dict):
            return self._malformed_search_response(selector, query_type)
        engine = str(value.get("engine", ""))
        if engine != query_type:
            return self._malformed_search_response(selector, query_type)
        total_matches = value.get("nodeCount", 0)
        raw_nodes = value.get("nodes", [])
        if not isinstance(total_matches, int) or not isinstance(raw_nodes, list):
            return self._malformed_search_response(selector, query_type)

        nodes = tuple(
            DomSearchNode(
                index=int(item.get("index", position)),
                tag_name=str(item.get("tagName", "")),
                id=str(item.get("id", "")),
                class_name=str(item.get("className", "")),
                text=str(item.get("text", "")),
                href=str(item.get("href", "")),
                type=str(item.get("type", "")),
                value=str(item.get("value", "")),
                name=str(item.get("name", "")),
            )
            for position, item in enumerate(raw_nodes[:limit])
            if isinstance(item, dict)
        )
        return DomSearchResult(
            selector=selector,
            engine=engine,
            nodes=nodes,
            total_matches=total_matches,
        )

    def _build_dom_search_expression(
        self,
        selector: str,
        query_type: str,
        limit: int,
    ) -> str:
        encoded_selector = json.dumps(selector)
        node_projection = (
            "index:i,tagName:node.tagName||'',id:node.id||'',"
            "className:typeof node.className==='string'?node.className:'',"
            "text:(node.textContent||'').trim().slice(0,500),"
            "href:node.href||'',type:node.getAttribute('type')||'',"
            "value:node.value||'',name:node.getAttribute('name')||''"
        )
        if query_type == "css":
            return (
                "(() => { const nodes = Array.from("
                f"document.querySelectorAll({encoded_selector}));"
                f"return {{engine:'css',nodeCount:nodes.length,"
                f"nodes:nodes.slice(0,{limit}).map((node,i)=>({{{node_projection}}}))}};"
                " })()"
            )
        return (
            "(() => { const result = document.evaluate("
            f"{encoded_selector},document,null,"
            "XPathResult.ORDERED_NODE_SNAPSHOT_TYPE,null);"
            "const nodes = [];"
            "for (let i=0;i<result.snapshotLength;i++) nodes.push(result.snapshotItem(i));"
            f"return {{engine:'xpath',nodeCount:result.snapshotLength,"
            f"nodes:nodes.slice(0,{limit}).map((node,i)=>({{{node_projection}}}))}};"
            " })()"
        )

    @staticmethod
    def _malformed_search_response(selector: str, query_type: str) -> DomSearchResult:
        return DomSearchResult(
            selector=selector,
            engine=query_type,
            total_matches=0,
            error=DomSearchError(
                stage="parse-response",
                message="Runtime.evaluate returned a malformed selector search result",
            ),
        )

    @traced
    async def wait_for_expression(
        self,
        session_id: str,
        expression: str,
        *,
        timeout: float = 10.0,
        poll_interval: float | None = None,
    ) -> Any:
        """Poll a JavaScript predicate until it returns a truthy value."""
        effective_interval = self._validate_poll_contract(timeout, poll_interval)
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            value = await self.evaluate(
                session_id,
                expression,
                await_promise=False,
            )
            if value:
                return value
            await asyncio.sleep(effective_interval)
        raise PageDriverError(f"timed out waiting for expression: {expression}")

    @traced
    async def wait_for_selector(
        self,
        session_id: str,
        selector: str,
        *,
        query_type: str = "css",
        timeout: float = 10.0,
        poll_interval: float | None = None,
    ) -> SelectorWaitResult:
        """Poll a live-page CSS/XPath selector until it matches a node."""
        effective_interval = self._validate_poll_contract(timeout, poll_interval)
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            result = await self.search_dom(
                session_id,
                selector,
                query_type=query_type,
                limit=1,
            )
            if result.error is not None:
                return SelectorWaitResult(
                    found=False,
                    selector=selector,
                    engine=query_type,
                    match_count=0,
                    error=result.error,
                )
            if result.total_matches > 0:
                return SelectorWaitResult(
                    found=True,
                    selector=selector,
                    engine=query_type,
                    match_count=result.total_matches,
                )
            await asyncio.sleep(effective_interval)
        return SelectorWaitResult(
            found=False,
            selector=selector,
            engine=query_type,
            match_count=0,
            timed_out=True,
        )

    def _validate_poll_contract(
        self,
        timeout: float,
        poll_interval: float | None,
    ) -> float:
        if (
            not math.isfinite(timeout)
            or not self.min_wait_timeout <= timeout <= self.max_wait_timeout
        ):
            raise PageDriverError(
                f"timeout must be finite and between {self.min_wait_timeout} and "
                f"{self.max_wait_timeout} seconds"
            )
        effective_interval = self.default_poll_interval if poll_interval is None else poll_interval
        if (
            not math.isfinite(effective_interval)
            or not self.min_poll_interval <= effective_interval <= timeout
        ):
            raise PageDriverError(
                f"poll_interval must be finite and between {self.min_poll_interval} "
                "and timeout seconds"
            )
        return effective_interval

    @traced
    async def screenshot(
        self,
        session_id: str,
        *,
        image_format: str = "png",
        capture_beyond_viewport: bool = True,
    ) -> bytes:
        """Capture a screenshot and return its bytes."""
        effective_format = image_format.lower()
        if effective_format not in self.allowed_screenshot_formats:
            raise PageDriverError("screenshot format must be one of: jpeg, png, webp")
        result = await self.tabs.send_to_tab(
            session_id,
            "Page.captureScreenshot",
            {
                "format": effective_format,
                "captureBeyondViewport": capture_beyond_viewport,
            },
        )
        data = result.get("data")
        if not isinstance(data, str):
            raise PageDriverError("Page.captureScreenshot did not return base64 data")
        try:
            screenshot = base64.b64decode(data, validate=True)
        except Exception as exc:
            raise PageDriverError("screenshot data is not valid base64") from exc
        if len(screenshot) > self.max_screenshot_bytes:
            raise PageDriverError(f"screenshot exceeds {self.max_screenshot_bytes} byte limit")
        return screenshot

    @traced
    async def pdf(
        self,
        session_id: str,
        *,
        landscape: bool = False,
        print_background: bool = True,
    ) -> bytes:
        """Print the tab to PDF bytes via Page.printToPDF."""
        result = await self.tabs.send_to_tab(
            session_id,
            "Page.printToPDF",
            {"landscape": landscape, "printBackground": print_background},
        )
        data = result.get("data")
        if not isinstance(data, str):
            raise PageDriverError("Page.printToPDF did not return base64 data")
        try:
            document = base64.b64decode(data, validate=True)
        except Exception as exc:
            raise PageDriverError("pdf data is not valid base64") from exc
        if len(document) > self.max_screenshot_bytes:
            raise PageDriverError(f"pdf exceeds {self.max_screenshot_bytes} byte limit")
        return document
