"""Tests for high-level scenario composition."""

from __future__ import annotations

from typing import Any

import pytest

from cdp_buddy.core.input import InputDriver
from cdp_buddy.core.page import PageDriver
from cdp_buddy.core.scenario import ScenarioDriver, ScenarioError
from cdp_buddy.core.tabs import TabManager
from tests.core.fake_cdp import FakeCDPClient
from tests.core.test_input import RecordingTabs


class ScenarioTabs(RecordingTabs):
    async def send_to_tab(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        expression = (params or {}).get("expression", "")
        if method == "Runtime.evaluate" and "actionable" in expression:
            self.commands.append((method, dict(params or {}), session_id))
            return {
                "result": {
                    "value": {
                        "url": "https://example.test/",
                        "title": "Example",
                        "readyState": "complete",
                        "text": "hello",
                        "links": [{"text": "home", "href": "https://example.test/"}],
                        "forms": [],
                        "actionable": [{"text": "go", "selector": "#go"}],
                    }
                }
            }
        if method == "Runtime.evaluate" and "tagName" in expression:
            self.commands.append((method, dict(params or {}), session_id))
            return {"result": {"value": "INPUT"}}
        if method == "Page.navigate":
            self.commands.append((method, dict(params or {}), session_id))
            return {"frameId": "frame-1"}
        if method == "Runtime.evaluate" and "performance.timeOrigin" in expression:
            self.commands.append((method, dict(params or {}), session_id))
            navigated = any(m == "Page.navigate" for m, _, _ in self.commands)
            state = (
                {"href": "https://example.test/", "readyState": "complete", "timeOrigin": 2.0}
                if navigated
                else {"href": "about:blank", "readyState": "complete", "timeOrigin": 1.0}
            )
            return {"result": {"value": state}}
        return await super().send_to_tab(session_id, method, params)


def _driver() -> tuple[ScenarioDriver, ScenarioTabs]:
    tabs = ScenarioTabs()
    page = PageDriver(tabs, poll_interval=0.01)
    return ScenarioDriver(tabs, page, InputDriver(tabs)), tabs


@pytest.mark.asyncio
async def test_page_digest_is_one_bounded_observation() -> None:
    driver, _ = _driver()
    digest = await driver.page_digest("session-1")
    assert digest.title == "Example"
    assert digest.actionable[0]["selector"] == "#go"


@pytest.mark.asyncio
async def test_run_steps_executes_sequence_and_rejects_unknown() -> None:
    driver, tabs = _driver()
    result = await driver.run_steps(
        "session-1",
        [
            {"action": "navigate", "url": "https://example.test/"},
            {"action": "click", "selector": "#go"},
            {"action": "type", "selector": "#q", "text": "hi"},
            {"action": "press", "key": "Enter"},
        ],
    )
    assert [step.success for step in result.steps] == [True, True, True, True]
    assert result.digest is not None and result.digest.title == "Example"

    with pytest.raises(ScenarioError, match="unsupported step action"):
        await driver.run_steps("session-1", [{"action": "evaluate", "expression": "1"}])
    with pytest.raises(ScenarioError, match="unsupported step keys"):
        await driver.run_steps("session-1", [{"action": "click", "selector": "#a", "evil": 1}])


@pytest.mark.asyncio
async def test_run_steps_stops_on_error_by_default() -> None:
    driver, tabs = _driver()
    tabs.element_found = False
    result = await driver.run_steps(
        "session-1",
        [
            {"action": "click", "selector": "#missing"},
            {"action": "press", "key": "Enter"},
        ],
    )
    assert len(result.steps) == 1
    assert result.steps[0].success is False
    assert result.digest is None


@pytest.mark.asyncio
async def test_fill_form_fills_all_fields_in_one_call() -> None:
    driver, tabs = _driver()
    result = await driver.fill_form(
        "session-1",
        [
            {"selector": "#user", "value": "ricky"},
            {"selector": "#pass", "value": "secret"},
        ],
        submit_selector="#go",
    )
    assert result.filled == ("#user", "#pass")
    assert result.submitted is True
    inserts = [p for m, p, _ in tabs.commands if m == "Input.insertText"]
    assert [p["text"] for p in inserts] == ["ricky", "secret"]


@pytest.mark.asyncio
async def test_run_steps_diff_mode_returns_only_changes() -> None:
    driver, _ = _driver()
    result = await driver.run_steps(
        "session-1",
        [{"action": "press", "key": "Enter"}],
        digest_mode="diff",
    )
    assert result.digest is None
    assert result.diff is not None
    assert result.diff.url is None  # unchanged parts omitted
    assert result.diff.links_added == ()

    with pytest.raises(ScenarioError, match="digest_mode"):
        await driver.run_steps(
            "session-1", [{"action": "press", "key": "Enter"}], digest_mode="everything"
        )
