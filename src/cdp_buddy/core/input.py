"""Trusted input primitives over the CDP Input domain.

Unlike synthetic JavaScript events from Runtime.evaluate, Input-domain
events are trusted (``isTrusted=true``) and reach canvas, rich-text
editors, hover menus, and native focus handling. Element targeting
resolves a selector to viewport coordinates in the page (Chrome stays
the DOM truth source), then dispatches real mouse/keyboard events.
"""

from __future__ import annotations

from typing import Any

from cells import json

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.contracts import InputActionResult
from cdp_buddy.core.tabs import TabManager
from cdp_buddy.tracing import traced


class InputDriverError(CDPError):
    """Raised when an input action cannot be resolved or dispatched."""


# Named keys agents actually press; single characters pass through as-is.
_KEY_CODES: dict[str, tuple[str, int]] = {
    "Enter": ("Enter", 13),
    "Tab": ("Tab", 9),
    "Escape": ("Escape", 27),
    "Backspace": ("Backspace", 8),
    "Delete": ("Delete", 46),
    "ArrowUp": ("ArrowUp", 38),
    "ArrowDown": ("ArrowDown", 40),
    "ArrowLeft": ("ArrowLeft", 37),
    "ArrowRight": ("ArrowRight", 39),
    "Home": ("Home", 36),
    "End": ("End", 35),
    "PageUp": ("PageUp", 33),
    "PageDown": ("PageDown", 34),
    "Space": ("Space", 32),
}

_BUTTONS = frozenset({"left", "middle", "right"})


class InputDriver:
    """Compose Input-domain mouse/keyboard actions for one attached tab."""

    def __init__(self, tabs: TabManager) -> None:
        self.tabs = tabs
        self.max_text_length = 10_000
        self.max_scroll_delta = 100_000

    @traced
    async def click(
        self,
        session_id: str,
        *,
        selector: str | None = None,
        query_type: str = "css",
        x: float | None = None,
        y: float | None = None,
        button: str = "left",
        click_count: int = 1,
    ) -> InputActionResult:
        """Click an element (by selector) or a viewport point (by x/y)."""
        if button not in _BUTTONS:
            raise InputDriverError("button must be one of: left, middle, right")
        if not 1 <= click_count <= 3:
            raise InputDriverError("click_count must be between 1 and 3")
        point_x, point_y = await self._resolve_point(
            session_id, selector=selector, query_type=query_type, x=x, y=y
        )
        await self._mouse(session_id, "mouseMoved", point_x, point_y)
        for _ in range(click_count):
            await self._mouse(
                session_id,
                "mousePressed",
                point_x,
                point_y,
                button=button,
                click_count=click_count,
            )
            await self._mouse(
                session_id,
                "mouseReleased",
                point_x,
                point_y,
                button=button,
                click_count=click_count,
            )
        return InputActionResult(
            action="click", success=True, selector=selector, x=point_x, y=point_y
        )

    @traced
    async def type_text(
        self,
        session_id: str,
        text: str,
        *,
        selector: str | None = None,
        query_type: str = "css",
    ) -> InputActionResult:
        """Insert text as trusted input, optionally focusing a selector first."""
        if not text:
            raise InputDriverError("text must not be empty")
        if len(text) > self.max_text_length:
            raise InputDriverError(f"text exceeds {self.max_text_length} character limit")
        if selector is not None:
            await self.click(session_id, selector=selector, query_type=query_type)
        await self.tabs.send_to_tab(session_id, "Input.insertText", {"text": text})
        return InputActionResult(action="type_text", success=True, selector=selector)

    @traced
    async def press_key(
        self,
        session_id: str,
        key: str,
        *,
        modifiers: int = 0,
    ) -> InputActionResult:
        """Press one named key (Enter, Tab, Escape, arrows, ...) or character."""
        if not key:
            raise InputDriverError("key must not be empty")
        if not 0 <= modifiers <= 15:
            raise InputDriverError(
                "modifiers must be a bitmask 0-15 (Alt=1, Ctrl=2, Meta=4, Shift=8)"
            )
        default_code = f"Key{key.upper()}" if len(key) == 1 and key.isalpha() else key
        code, virtual_key = _KEY_CODES.get(key, (default_code, 0))
        params: dict[str, Any] = {
            "key": " " if key == "Space" else key,
            "code": code,
            "modifiers": modifiers,
        }
        if virtual_key:
            params["windowsVirtualKeyCode"] = virtual_key
            params["nativeVirtualKeyCode"] = virtual_key
        if len(key) == 1 and not modifiers:
            params["text"] = key
        if modifiers & 2 and key.lower() == "a":
            # Trusted select-all; a bare Ctrl+A key event does not select
            # in headless/rich editors, the editing command does.
            params["commands"] = ["selectAll"]
        await self.tabs.send_to_tab(
            session_id, "Input.dispatchKeyEvent", {"type": "keyDown", **params}
        )
        await self.tabs.send_to_tab(
            session_id, "Input.dispatchKeyEvent", {"type": "keyUp", **params}
        )
        return InputActionResult(action="press_key", success=True, detail=key)

    @traced
    async def scroll(
        self,
        session_id: str,
        *,
        delta_x: float = 0,
        delta_y: float = 600,
        selector: str | None = None,
        query_type: str = "css",
        x: float | None = None,
        y: float | None = None,
    ) -> InputActionResult:
        """Wheel-scroll at an element, a point, or the viewport center."""
        if abs(delta_x) > self.max_scroll_delta or abs(delta_y) > self.max_scroll_delta:
            raise InputDriverError("scroll delta exceeds limit")
        if selector is not None or x is not None or y is not None:
            point_x, point_y = await self._resolve_point(
                session_id, selector=selector, query_type=query_type, x=x, y=y
            )
        else:
            center = await self._evaluate(
                session_id,
                "({x: window.innerWidth / 2, y: window.innerHeight / 2})",
            )
            point_x = float(center.get("x", 0)) if isinstance(center, dict) else 0.0
            point_y = float(center.get("y", 0)) if isinstance(center, dict) else 0.0
        await self.tabs.send_to_tab(
            session_id,
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": point_x,
                "y": point_y,
                "deltaX": delta_x,
                "deltaY": delta_y,
            },
        )
        return InputActionResult(
            action="scroll", success=True, selector=selector, x=point_x, y=point_y
        )

    async def _resolve_point(
        self,
        session_id: str,
        *,
        selector: str | None,
        query_type: str,
        x: float | None,
        y: float | None,
    ) -> tuple[float, float]:
        if selector is not None and (x is not None or y is not None):
            raise InputDriverError("pass either selector or x/y, not both")
        if selector is None:
            if x is None or y is None:
                raise InputDriverError("selector or both x and y are required")
            return float(x), float(y)
        if query_type not in {"css", "xpath"}:
            raise InputDriverError("query_type must be 'css' or 'xpath'")
        encoded = json.dumps(selector)
        if query_type == "css":
            lookup = f"document.querySelector({encoded})"
        else:
            lookup = (
                f"document.evaluate({encoded}, document, null, "
                "XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue"
            )
        expression = (
            "(() => { const node = " + lookup + ";"
            " if (!node) return {found: false};"
            " node.scrollIntoView({block: 'center', inline: 'center'});"
            " const rect = node.getBoundingClientRect();"
            " return {found: true, x: rect.left + rect.width / 2,"
            " y: rect.top + rect.height / 2,"
            " width: rect.width, height: rect.height}; })()"
        )
        value = await self._evaluate(session_id, expression)
        if not isinstance(value, dict) or not value.get("found"):
            raise InputDriverError(f"element not found for selector: {selector}")
        if not value.get("width") or not value.get("height"):
            raise InputDriverError(f"element has no visible box: {selector}")
        return float(value["x"]), float(value["y"])

    async def _evaluate(self, session_id: str, expression: str) -> Any:
        result = await self.tabs.send_to_tab(
            session_id,
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": False, "returnByValue": True},
        )
        details = result.get("exceptionDetails")
        if details:
            exception = details.get("exception") or {}
            raise InputDriverError(
                str(exception.get("description") or details.get("text") or "evaluate failed")
            )
        return result.get("result", {}).get("value")

    async def _mouse(
        self,
        session_id: str,
        event_type: str,
        x: float,
        y: float,
        *,
        button: str | None = None,
        click_count: int | None = None,
    ) -> None:
        params: dict[str, Any] = {"type": event_type, "x": x, "y": y}
        if button is not None:
            params["button"] = button
        if click_count is not None:
            params["clickCount"] = click_count
        await self.tabs.send_to_tab(session_id, "Input.dispatchMouseEvent", params)
