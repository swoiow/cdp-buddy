"""Recording tab transport for input and scenario tests."""

from __future__ import annotations

from typing import Any

from cdp_buddy.core.tabs import TabManager
from tests.support.fake_cdp import FakeCDPClient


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
