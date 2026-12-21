"""Tests for trusted Input-domain primitives."""

from __future__ import annotations

from typing import Any

import pytest

from cdp_buddy.core.input import InputDriver, InputDriverError
from cdp_buddy.core.tabs import TabManager
from tests.core.fake_cdp import FakeCDPClient


class RecordingTabs(TabManager):
    def __init__(self) -> None:
        super().__init__(FakeCDPClient())
        self.commands: list[tuple[str, dict[str, Any], str | None]] = []
        self.element_found = True

    async def send_to_tab(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.commands.append((method, dict(params or {}), session_id))
        if method == "Runtime.evaluate":
            expression = (params or {}).get("expression", "")
            if "scrollIntoView" in expression:
                value = (
                    {"found": True, "x": 50.0, "y": 60.0, "width": 20, "height": 10}
                    if self.element_found
                    else {"found": False}
                )
                return {"result": {"value": value}}
            if "innerWidth" in expression:
                return {"result": {"value": {"x": 400.0, "y": 300.0}}}
        return {}


@pytest.mark.asyncio
async def test_click_selector_dispatches_trusted_mouse_sequence() -> None:
    tabs = RecordingTabs()
    driver = InputDriver(tabs)

    result = await driver.click("session-1", selector="button.go")

    assert result.success is True
    assert (result.x, result.y) == (50.0, 60.0)
    mouse = [params for method, params, _ in tabs.commands if method == "Input.dispatchMouseEvent"]
    assert [event["type"] for event in mouse] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert mouse[1]["button"] == "left"


@pytest.mark.asyncio
async def test_click_missing_element_and_ambiguous_target_error() -> None:
    tabs = RecordingTabs()
    tabs.element_found = False
    driver = InputDriver(tabs)

    with pytest.raises(InputDriverError, match="element not found"):
        await driver.click("session-1", selector="#nope")
    with pytest.raises(InputDriverError, match="either selector or x/y"):
        await driver.click("session-1", selector="#a", x=1, y=2)
    with pytest.raises(InputDriverError, match="required"):
        await driver.click("session-1")


@pytest.mark.asyncio
async def test_type_text_focuses_then_inserts_and_press_key_maps_codes() -> None:
    tabs = RecordingTabs()
    driver = InputDriver(tabs)

    await driver.type_text("session-1", "hello", selector="input[name=q]")
    await driver.press_key("session-1", "Enter")

    methods = [method for method, _, _ in tabs.commands]
    assert "Input.insertText" in methods
    key_events = [
        params for method, params, _ in tabs.commands if method == "Input.dispatchKeyEvent"
    ]
    assert [event["type"] for event in key_events] == ["keyDown", "keyUp"]
    assert key_events[0]["key"] == "Enter"
    assert key_events[0]["windowsVirtualKeyCode"] == 13


@pytest.mark.asyncio
async def test_scroll_defaults_to_viewport_center() -> None:
    tabs = RecordingTabs()
    driver = InputDriver(tabs)

    result = await driver.scroll("session-1", delta_y=800)

    assert (result.x, result.y) == (400.0, 300.0)
    wheel = tabs.commands[-1][1]
    assert wheel["type"] == "mouseWheel"
    assert wheel["deltaY"] == 800
