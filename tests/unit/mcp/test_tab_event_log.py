"""Bounded tab event log contract."""

from dataclasses import dataclass
from typing import Any

import pytest

from cdp_buddy.mcp.server import TabEventLog, TabEventLogSettings


@pytest.mark.asyncio
async def test_tab_event_log_records_filters_and_bounds() -> None:
    log = TabEventLog(TabEventLogSettings(capacity=3, max_returned_events=2))
    for index in range(1, 6):
        log.record(_FakeTabEvent(f"target-{index % 2}", f"Network.event-{index}"))

    assert [event.seq for event in log.query()] == [3, 4]
    assert [event.seq for event in log.query(target_id="target-0")] == [4]
    assert [event.seq for event in log.query(method_prefix="Network.event")] == [3, 4]
    assert [event.seq for event in log.query(since_seq=4, limit=1)] == [5]


@dataclass(frozen=True, slots=True)
class _FakeTabEvent:
    target_id: str
    method: str
    session_id: str = "session-1"
    params: dict[str, Any] = None  # type: ignore[assignment]
