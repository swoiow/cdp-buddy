"""Console issue projection in the observation center."""

from __future__ import annotations

from cdp_buddy.core.contracts import TabEvent
from cdp_buddy.core.observe import ObservationCenter
from cdp_buddy.core.tabs import TabManager
from tests.support.fake_cdp import FakeCDPClient


def _event(method: str, params: dict) -> TabEvent:
    return TabEvent(target_id="tab-1", session_id="s1", method=method, params=params)


def test_console_errors_and_exceptions_projected_info_dropped() -> None:
    center = ObservationCenter(TabManager(FakeCDPClient()))
    center.record(
        _event("Runtime.consoleAPICalled", {"type": "error", "args": [{"value": "boom"}]})
    )
    center.record(_event("Runtime.consoleAPICalled", {"type": "log", "args": [{"value": "noise"}]}))
    center.record(
        _event(
            "Runtime.exceptionThrown",
            {
                "exceptionDetails": {
                    "text": "Uncaught",
                    "exception": {"description": "TypeError: x"},
                }
            },
        )
    )
    center.record(
        _event("Log.entryAdded", {"entry": {"level": "warning", "text": "slow resource"}})
    )

    issues = center.list_console_issues("tab-1")
    assert [(i.level, i.source) for i in issues] == [
        ("error", "console"),
        ("error", "exception"),
        ("warning", "log"),
    ]
    assert issues[0].text == "boom"
