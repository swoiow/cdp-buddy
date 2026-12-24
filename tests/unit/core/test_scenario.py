"""Tests for high-level scenario composition."""

from __future__ import annotations

import re
from typing import Any

import pytest
from cells import json

from cdp_buddy.core.input import InputDriver
from cdp_buddy.core.page import PageDriver
from cdp_buddy.core.scenario import ScenarioDriver, ScenarioError
from tests.support.recording_tabs import RecordingTabs


class ScenarioTabs(RecordingTabs):
    def __init__(self) -> None:
        super().__init__()
        self.selected: str | None = None
        self.values = {"#user": "old-user", "#pass": "old-pass"}
        self.accept_writes = True
        self.modes: dict[str, str] = {}
        self.verify_calls = 0
        self.verification_result: list[bool] | None = None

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

        def selector_from(expr):
            match = re.search(r'document\.(?:querySelector|evaluate)\(("(?:[^"\\]|\\.)*")', expr)
            assert match is not None
            return json.loads(match.group(1))

        if method == "Runtime.evaluate" and "n.selectionStart === 0" in expression:
            self.commands.append((method, dict(params or {}), session_id))
            self.selected = selector_from(expression)
            return {"result": {"value": True}}
        if method == "Runtime.evaluate" and "n.value ===" in expression:
            self.commands.append((method, dict(params or {}), session_id))
            self.verify_calls += 1
            matches = [
                self.values.get(selector_from(part)) == json.loads(expected)
                for part, expected in re.findall(
                    r"(\(\(\) => \{ try \{ const n = .*?; return !!n && n.value === )"
                    r'("(?:[^"\\]|\\.)*")',
                    expression,
                )
            ]
            return {
                "result": {
                    "value": self.verification_result
                    if self.verification_result is not None
                    else matches
                }
            }
        if method == "Runtime.evaluate" and "n.tagName" in expression:
            self.commands.append((method, dict(params or {}), session_id))
            return {"result": {"value": self.modes.get(selector_from(expression), "text")}}
        if method == "Input.insertText" and self.selected is not None and self.accept_writes:
            self.values[self.selected] = (params or {})["text"]
        if (
            method == "Input.dispatchKeyEvent"
            and self.selected is not None
            and self.accept_writes
            and (params or {}).get("key") == "Backspace"
        ):
            self.values[self.selected] = ""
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
    assert result.verified is True
    assert tabs.verify_calls == 1
    assert tabs.values == {"#user": "ricky", "#pass": "secret"}
    verify_index = next(
        i
        for i, (m, p, _) in enumerate(tabs.commands)
        if m == "Runtime.evaluate" and "n.value ===" in p.get("expression", "")
    )
    submit_index = next(
        i
        for i, (m, p, _) in enumerate(tabs.commands)
        if m == "Runtime.evaluate"
        and "#go" in p.get("expression", "")
        and "scrollIntoView" in p["expression"]
    )
    assert verify_index < submit_index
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


@pytest.mark.asyncio
async def test_fill_form_verification_failure_prevents_submit_and_redacts_values() -> None:
    driver, tabs = _driver()
    tabs.accept_writes = False
    with pytest.raises(ScenarioError, match="verification failed") as exc:
        await driver.fill_form(
            "session-1", [{"selector": "#pass", "value": "sensitive-value"}], submit_selector="#go"
        )
    assert "#pass" in str(exc.value)
    assert "sensitive-value" not in str(exc.value) and "old-pass" not in str(exc.value)
    assert tabs.verify_calls == 1
    assert not any("#go" in p.get("expression", "") for _, p, _ in tabs.commands)


@pytest.mark.asyncio
async def test_fill_form_explicit_verify_false_does_not_claim_verified() -> None:
    driver, tabs = _driver()
    tabs.accept_writes = False
    result = await driver.fill_form(
        "session-1", [{"selector": "#user", "value": "ricky"}], verify=False
    )
    assert result.filled == ("#user",)
    assert result.verified is False
    assert tabs.verify_calls == 0


@pytest.mark.asyncio
async def test_fill_form_empty_value_replaces_and_verifies() -> None:
    driver, tabs = _driver()
    result = await driver.fill_form("session-1", [{"selector": "#user", "value": ""}])
    assert result.verified and tabs.values["#user"] == ""
    assert any(
        p.get("key") == "Backspace" for m, p, _ in tabs.commands if m == "Input.dispatchKeyEvent"
    )


@pytest.mark.asyncio
async def test_fill_form_rejects_malformed_later_field_before_any_edits() -> None:
    driver, tabs = _driver()
    with pytest.raises(ScenarioError, match="query_type"):
        await driver.fill_form(
            "session-1",
            [
                {"selector": "#user", "value": "ricky"},
                {"selector": "#pass", "value": "secret", "query_type": "other"},
            ],
        )
    assert tabs.commands == []


@pytest.mark.asyncio
async def test_fill_form_does_not_submit_on_malformed_verification_response() -> None:
    driver, tabs = _driver()
    tabs.verification_result = []
    with pytest.raises(ScenarioError, match="invalid result"):
        await driver.fill_form(
            "session-1", [{"selector": "#user", "value": "ricky"}], submit_selector="#go"
        )
    assert not any("#go" in p.get("expression", "") for _, p, _ in tabs.commands)


def test_form_trace_does_not_log_input_or_verification_expression() -> None:
    from cdp_buddy.tracing import _arguments

    def call(target_id, expression, text):
        pass

    logged = _arguments(call, ("tab-1", "n.value === 'sensitive'", "sensitive"), {})
    assert logged["target_id"] == "tab-1"
    assert "sensitive" not in str(logged)
    assert logged["expression"].startswith("<redacted")
    assert logged["text"].startswith("<redacted")
