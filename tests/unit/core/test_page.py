"""Tests for generic page-level CDP composition."""

from __future__ import annotations

import base64
from typing import Any

import pytest

from cdp_buddy.core.contracts import SelectorWaitResult
from cdp_buddy.core.page import PageDriver, PageDriverError
from cdp_buddy.core.tabs import TabManager
from tests.support.fake_cdp import FakeCDPClient


class RecordingTabManager(TabManager):
    """TabManager with deterministic page command responses."""

    def __init__(self) -> None:
        super().__init__(FakeCDPClient())
        self.page_commands: list[tuple[str, dict[str, Any], str | None]] = []
        self.screenshot_responses: list[str] = []
        self.navigated = False
        self.navigate_error_text: str | None = None

    async def send_to_tab(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        command_params = dict(params or {})
        self.page_commands.append((method, command_params, session_id))
        if method == "Page.enable":
            return {}
        if method == "Runtime.evaluate":
            expression = command_params.get("expression", "")
            if expression.startswith("(() => {"):
                if "invalid-selector" in expression:
                    return {
                        "exceptionDetails": {
                            "text": "Uncaught",
                            "exception": {"description": "SyntaxError: invalid selector"},
                        }
                    }
                if '"missing-node"' in expression:
                    return {"result": {"value": {"engine": "css", "nodeCount": 0, "nodes": []}}}
                if '"main"' in expression:
                    return {
                        "result": {
                            "value": {
                                "engine": "css",
                                "nodeCount": 2,
                                "nodes": [
                                    {
                                        "index": 0,
                                        "tagName": "main",
                                        "text": "Example",
                                    }
                                ],
                            }
                        }
                    }
            if expression == "document.readyState === 'complete'":
                return {"result": {"type": "boolean", "value": True}}
            if "performance.timeOrigin" in expression:
                state = (
                    {"href": "https://example.test/", "readyState": "complete", "timeOrigin": 2.0}
                    if self.navigated
                    else {"href": "about:blank", "readyState": "complete", "timeOrigin": 1.0}
                )
                return {"result": {"type": "object", "value": state}}
            if expression == "1 + 1":
                return {"result": {"type": "number", "value": 2}}
            if expression == "throw new Error('boom')":
                return {
                    "result": {"type": "object"},
                    "exceptionDetails": {
                        "text": "Uncaught",
                        "exception": {
                            "className": "Error",
                            "description": "Error: boom",
                            "stackTrace": {
                                "callFrames": [
                                    {
                                        "functionName": "boom",
                                        "url": "https://example.test/script.js",
                                        "lineNumber": 1,
                                        "columnNumber": 2,
                                    }
                                ]
                            },
                        },
                        "lineNumber": 3,
                        "columnNumber": 4,
                    },
                }
            if expression == "false":
                return {"result": {"type": "boolean", "value": False}}
        if method == "Page.navigate":
            self.navigated = True
            if self.navigate_error_text:
                return {"frameId": "frame-1", "errorText": self.navigate_error_text}
            return {"frameId": "frame-1", "loaderId": "loader-1"}
        if method == "Page.captureScreenshot":
            if self.screenshot_responses:
                return {"data": self.screenshot_responses.pop(0)}
            return {"data": "eA=="}
        return await super().send_to_tab(session_id, method, command_params)


@pytest.mark.asyncio
async def test_page_driver_navigates_and_waits_for_load() -> None:
    manager = RecordingTabManager()
    driver = PageDriver(manager, poll_interval=0.01)
    manager.targets_by_session["session-1"] = "target-1"
    manager.sessions["target-1"] = "session-1"

    result = await driver.navigate("session-1", "https://example.test/")

    assert result["frameId"] == "frame-1"
    assert ("Page.enable", {}, "session-1") in manager.page_commands
    assert ("Page.navigate", {"url": "https://example.test/"}, "session-1") in manager.page_commands
    probes = [
        params
        for method, params, _ in manager.page_commands
        if method == "Runtime.evaluate" and "performance.timeOrigin" in params["expression"]
    ]
    assert len(probes) >= 2  # before + after navigation


@pytest.mark.asyncio
async def test_page_driver_evaluates_values_and_reports_exceptions() -> None:
    manager = RecordingTabManager()
    driver = PageDriver(manager)

    assert await driver.evaluate("session-1", "1 + 1", await_promise=False) == 2
    with pytest.raises(PageDriverError, match="Error: boom"):
        await driver.evaluate("session-1", "throw new Error('boom')")


@pytest.mark.asyncio
async def test_page_driver_evaluate_script_returns_bounded_exception_summary() -> None:
    manager = RecordingTabManager()
    driver = PageDriver(manager)

    success = await driver.evaluate_script("session-1", "1 + 1", await_promise=False)
    failure = await driver.evaluate_script("session-1", "throw new Error('boom')")

    assert success.value == 2
    assert success.error is None
    assert failure.value is None
    assert failure.error is not None
    assert failure.error.message == "Error: boom"
    assert failure.error.exception_type == "Error"
    assert failure.error.line_number == 3
    assert failure.error.column_number == 4
    assert failure.error.stack_frames[0].function_name == "boom"


@pytest.mark.asyncio
async def test_page_driver_poll_timeout_and_screenshot() -> None:
    manager = RecordingTabManager()
    driver = PageDriver(manager, poll_interval=0.01)

    with pytest.raises(PageDriverError, match="timed out"):
        await driver.wait_for_expression("session-1", "false", timeout=0.02)
    assert await driver.screenshot("session-1") == b"x"


@pytest.mark.asyncio
async def test_page_driver_wait_for_selector_success_timeout_and_error() -> None:
    manager = RecordingTabManager()
    driver = PageDriver(manager, poll_interval=0.01)

    found = await driver.wait_for_selector("session-1", "main", timeout=0.02)
    timed_out = await driver.wait_for_selector("session-1", "missing-node", timeout=0.02)
    invalid = await driver.wait_for_selector("session-1", "invalid-selector", timeout=0.02)

    assert found == SelectorWaitResult(
        found=True,
        selector="main",
        engine="css",
        match_count=2,
    )
    assert timed_out == SelectorWaitResult(
        found=False,
        selector="missing-node",
        engine="css",
        match_count=0,
        timed_out=True,
    )
    assert invalid.error is not None
    assert invalid.error.stage == "evaluate-expression"
    assert invalid.error.message == "SyntaxError: invalid selector"


@pytest.mark.asyncio
async def test_page_driver_wait_contract_validation() -> None:
    manager = RecordingTabManager()
    driver = PageDriver(manager, poll_interval=0.01)

    with pytest.raises(PageDriverError, match="timeout must be finite"):
        await driver.wait_for_expression("session-1", "false", timeout=61)
    with pytest.raises(PageDriverError, match="poll_interval must be finite"):
        await driver.wait_for_expression("session-1", "false", timeout=1, poll_interval=0.001)


@pytest.mark.asyncio
async def test_page_driver_screenshot_rejects_invalid_contract() -> None:
    manager = RecordingTabManager()
    driver = PageDriver(manager)
    manager.screenshot_responses = [
        "not-base64",
        base64.b64encode(b"x" * (5 * 1024 * 1024 + 1)).decode("ascii"),
    ]

    with pytest.raises(PageDriverError, match="format must be one of"):
        await driver.screenshot("session-1", image_format="invalid")
    with pytest.raises(PageDriverError, match="not valid base64"):
        await driver.screenshot("session-1", image_format="png")
    with pytest.raises(PageDriverError, match="exceeds"):
        await driver.screenshot("session-1", image_format="png")


@pytest.mark.asyncio
async def test_navigate_error_text_raises_with_detail() -> None:
    """QA P0-03: Page.navigate errorText must not report success."""
    manager = RecordingTabManager()
    manager.navigate_error_text = "net::ERR_NAME_NOT_RESOLVED"
    driver = PageDriver(manager, poll_interval=0.01)
    manager.targets_by_session["session-1"] = "target-1"
    manager.sessions["target-1"] = "session-1"

    with pytest.raises(PageDriverError, match="ERR_NAME_NOT_RESOLVED"):
        await driver.navigate("session-1", "https://nope.invalid/")


@pytest.mark.asyncio
async def test_navigate_timeout_is_seconds_and_bounded() -> None:
    """QA P0-03: timeout=30000 (ms thinking) errors, naming seconds."""
    manager = RecordingTabManager()
    driver = PageDriver(manager, poll_interval=0.01)
    manager.targets_by_session["session-1"] = "target-1"
    manager.sessions["target-1"] = "session-1"

    with pytest.raises(PageDriverError, match="seconds"):
        await driver.navigate("session-1", "https://example.test/", timeout=30000)


def test_search_expression_delimiters_balance() -> None:
    """QA P0-02 regression: generated JS must be syntactically balanced.

    The fake CDP client returns canned responses and cannot catch a
    malformed expression; delimiter balance would have caught the
    original extra-paren / misplaced-brace template bug.
    """
    driver = PageDriver(RecordingTabManager())
    for selector, query_type in (("a[href]", "css"), ("//a", "xpath"), ("body", "css")):
        expression = driver._build_dom_search_expression(selector, query_type, 5)
        assert expression.count("(") == expression.count(")"), expression
        assert expression.count("{") == expression.count("}"), expression
        assert expression.endswith("})()"), expression
