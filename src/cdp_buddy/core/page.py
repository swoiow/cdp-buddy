"""Generic page-level CDP composition primitives.

This module deliberately contains no product or UI-test business logic. It
only wraps common Page/Runtime commands behind small, reusable operations for
an already attached tab session.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.tabs import TabManager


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
        self.poll_interval = poll_interval

    async def navigate(
        self,
        session_id: str,
        url: str,
        *,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        """Navigate a tab and wait until its document has loaded."""
        await self.tabs.send_to_tab(session_id, "Page.enable", {})
        result = await self.tabs.send_to_tab(
            session_id,
            "Page.navigate",
            {"url": url},
        )
        await self.wait_for_expression(
            session_id,
            "document.readyState === 'complete'",
            timeout=timeout,
        )
        return result

    async def evaluate(
        self,
        session_id: str,
        expression: str,
        *,
        await_promise: bool = True,
        return_by_value: bool = True,
    ) -> Any:
        """Evaluate JavaScript and return its by-value result."""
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
            exception = details.get("exception", {})
            message = exception.get("description") or details.get("text") or "evaluation failed"
            raise PageDriverError(str(message))
        return result.get("result", {}).get("value")

    async def wait_for_expression(
        self,
        session_id: str,
        expression: str,
        *,
        timeout: float = 10.0,
    ) -> Any:
        """Poll a JavaScript predicate until it returns a truthy value."""
        deadline = asyncio.get_running_loop().time() + timeout
        last_value: Any = None
        while asyncio.get_running_loop().time() < deadline:
            last_value = await self.evaluate(
                session_id,
                expression,
                await_promise=False,
            )
            if last_value:
                return last_value
            await asyncio.sleep(self.poll_interval)
        raise PageDriverError(f"timed out waiting for expression: {expression}")

    async def screenshot(
        self,
        session_id: str,
        *,
        image_format: str = "png",
        capture_beyond_viewport: bool = True,
    ) -> bytes:
        """Capture a screenshot and return its bytes."""
        result = await self.tabs.send_to_tab(
            session_id,
            "Page.captureScreenshot",
            {
                "format": image_format,
                "captureBeyondViewport": capture_beyond_viewport,
            },
        )
        data = result.get("data")
        if not isinstance(data, str):
            raise PageDriverError("Page.captureScreenshot did not return base64 data")
        return base64.b64decode(data)
