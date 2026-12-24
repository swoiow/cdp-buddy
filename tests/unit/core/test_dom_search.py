"""Tests for native CSS/XPath DOM selector search."""

from __future__ import annotations

from typing import Any

import pytest

from cdp_buddy.cdp import CDPCommandError
from cdp_buddy.core.page import PageDriver, PageDriverError
from cdp_buddy.core.tabs import TabManager
from tests.support.fake_cdp import FakeCDPClient


class SearchRecordingTabManager(TabManager):
    """Return deterministic Runtime.evaluate search responses."""

    def __init__(self, response: dict[str, Any]) -> None:
        super().__init__(FakeCDPClient())
        self.response = response
        self.commands: list[tuple[str, dict[str, Any], str]] = []

    async def send_to_tab(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        command_params = dict(params or {})
        self.commands.append((method, command_params, session_id))
        if method == "Runtime.evaluate":
            return self.response
        raise CDPCommandError(-32000, "unexpected command")


def _success_response(query_type: str = "css") -> dict[str, Any]:
    return {
        "result": {
            "type": "object",
            "value": {
                "engine": query_type,
                "nodeCount": 2,
                "nodes": [
                    {
                        "index": 0,
                        "tagName": "A",
                        "id": "first",
                        "className": "link",
                        "text": "Example",
                        "href": "https://example.test",
                        "type": "",
                        "value": "",
                        "name": "",
                    },
                    {
                        "index": 1,
                        "tagName": "INPUT",
                        "id": "email",
                        "className": "field",
                        "text": "",
                        "href": "",
                        "type": "email",
                        "value": "a@b.test",
                        "name": "email",
                    },
                ],
            },
        }
    }


async def test_search_dom_runs_css_selector_in_page() -> None:
    manager = SearchRecordingTabManager(_success_response())
    driver = PageDriver(manager)

    result = await driver.search_dom("session-1", "a.link", query_type="css", limit=10)

    assert result.selector == "a.link"
    assert result.engine == "css"
    assert result.total_matches == 2
    assert len(result.nodes) == 2
    assert result.nodes[0].tag_name == "A"
    assert result.nodes[0].href == "https://example.test"
    assert result.nodes[1].name == "email"
    assert result.error is None
    method, params, session_id = manager.commands[0]
    assert method == "Runtime.evaluate"
    assert session_id == "session-1"
    assert params["awaitPromise"] is False
    assert params["returnByValue"] is True
    assert "document.querySelectorAll" in params["expression"]
    assert "a.link" in params["expression"]


async def test_search_dom_runs_xpath_in_page() -> None:
    manager = SearchRecordingTabManager(_success_response("xpath"))
    driver = PageDriver(manager)

    result = await driver.search_dom("session-1", "//a", query_type="xpath", limit=10)

    assert result.engine == "xpath"
    assert "document.evaluate" in manager.commands[0][1]["expression"]
    assert "//a" in manager.commands[0][1]["expression"]


async def test_search_dom_returns_structured_js_exception() -> None:
    manager = SearchRecordingTabManager(
        {
            "result": {"type": "object"},
            "exceptionDetails": {
                "text": "Uncaught",
                "exception": {
                    "type": "error",
                    "className": "SyntaxError",
                    "description": "SyntaxError: not a valid selector",
                },
            },
        }
    )
    driver = PageDriver(manager)

    result = await driver.search_dom("session-1", "a[")

    assert result.total_matches == 0
    assert result.nodes == ()
    assert result.error is not None
    assert result.error.stage == "evaluate-expression"
    assert result.error.exception_type == "SyntaxError"
    assert "not a valid selector" in result.error.message


async def test_search_dom_returns_structured_cdp_error() -> None:
    class FailingManager(SearchRecordingTabManager):
        async def send_to_tab(self, session_id: str, method: str, params=None):
            self.commands.append((method, dict(params or {}), session_id))
            raise CDPCommandError(-32000, "session is not attached")

    manager = FailingManager(_success_response())
    driver = PageDriver(manager)

    result = await driver.search_dom("session-1", "a")

    assert result.error is not None
    assert result.error.stage == "execute-search"
    assert result.error.cdp_code == -32000
    assert "session is not attached" in result.error.message


async def test_search_dom_rejects_invalid_arguments() -> None:
    driver = PageDriver(SearchRecordingTabManager(_success_response()))

    with pytest.raises(PageDriverError, match="selector must not be empty"):
        await driver.search_dom("session-1", "")
    with pytest.raises(PageDriverError, match="query_type"):
        await driver.search_dom("session-1", "a", query_type="plain")
    with pytest.raises(PageDriverError, match="limit"):
        await driver.search_dom("session-1", "a", limit=0)


async def test_search_dom_reports_malformed_response() -> None:
    manager = SearchRecordingTabManager({"result": {"type": "undefined"}})
    driver = PageDriver(manager)

    result = await driver.search_dom("session-1", "a")

    assert result.error is not None
    assert result.error.stage == "parse-response"
