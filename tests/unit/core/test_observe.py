"""Tests for observation sessions and network aggregation."""

from __future__ import annotations

import asyncio

import pytest

from cdp_buddy.core.contracts import TabEvent
from cdp_buddy.core.observe import (
    ObservationCenter,
    ObservationCenterError,
    ObservationCenterSettings,
)
from cdp_buddy.core.tabs import TabManager
from tests.support.fake_cdp import FakeCDPClient


def _event(
    target_id: str,
    method: str,
    params: dict[str, object],
    seq_session: str = "session-1",
) -> TabEvent:
    return TabEvent(
        target_id=target_id,
        session_id=seq_session,
        method=method,
        params=params,
    )


@pytest.mark.asyncio
async def test_observe_tab_attaches_enables_and_aggregates_network() -> None:
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs, settings=ObservationCenterSettings(max_returned_requests=2))

    result = await center.observe_tab("target-1", ["network", "page"])

    assert result.action == "started"
    assert result.domains == ("network", "page")
    assert (
        "Target.attachToTarget",
        {"targetId": "target-1", "flatten": True},
        None,
    ) in client.commands
    assert ("Network.enable", {}, "session-1") in client.commands
    assert ("Page.enable", {}, "session-1") in client.commands

    session_id = tabs.sessions["target-1"]
    await client.events.put(
        {
            "sessionId": session_id,
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "request-1",
                "type": "Document",
                "request": {"url": "https://example.test/", "method": "GET"},
            },
        }
    )
    await client.events.put(
        {
            "sessionId": session_id,
            "method": "Network.responseReceived",
            "params": {
                "requestId": "request-1",
                "type": "Document",
                "response": {"status": 200, "encodedDataLength": 120, "decodedBodyLength": 240},
            },
        }
    )
    await client.events.put(
        {
            "sessionId": session_id,
            "method": "Network.loadingFinished",
            "params": {"requestId": "request-1", "encodedDataLength": 120},
        }
    )
    await asyncio.sleep(0)

    page = center.list_network_requests("target-1")
    assert page.total_matching == 1
    request = page.requests[0]
    assert request.request_id == "request-1"
    assert request.url == "https://example.test/"
    assert request.method == "GET"
    assert request.status == 200
    assert request.resource_type == "Document"
    assert request.encoded_data_length == 120
    assert request.decoded_data_length == 240
    assert request.first_seq == 1
    assert request.last_seq == 3
    assert page.next_since_seq == 3
    await center.stop()
    await tabs.stop()


@pytest.mark.asyncio
async def test_observe_stop_only_disables_explicitly_enabled_domains() -> None:
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs)
    await tabs.attach_tab("target-1")
    await center.observe_tab("target-1", ["network", "page"])
    client.commands.clear()

    await center.stop_observing_tab("target-1", ["network"])

    assert ("Network.disable", {}, "session-1") in client.commands
    assert ("Page.disable", {}, "session-1") not in client.commands
    assert tabs.sessions == {"target-1": "session-1"}
    assert center.sessions["target-1"].domains == ("page",)

    with pytest.raises(ObservationCenterError):
        await center.stop_observing_tab("target-1", ["runtime"])

    await center.stop_observing_tab("target-1")
    assert ("Page.disable", {}, "session-1") in client.commands
    assert "target-1" not in center.sessions
    assert tabs.sessions == {"target-1": "session-1"}
    await tabs.stop()


@pytest.mark.asyncio
async def test_observe_reuses_session_and_does_not_duplicate_enable() -> None:
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs)
    await center.observe_tab("target-1", ["network"])
    client.commands.clear()

    await center.observe_tab("target-1", ["network", "page"])

    assert client.commands.count(("Network.enable", {}, "session-1")) == 0
    assert client.commands.count(("Page.enable", {}, "session-1")) == 1
    assert center.sessions["target-1"].domains == ("network", "page")
    await center.stop()
    await tabs.stop()


@pytest.mark.asyncio
async def test_observe_domain_validation_and_filters() -> None:
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs)

    with pytest.raises(ObservationCenterError):
        await center.observe_tab("target-1", ["fetch"])
    with pytest.raises(ObservationCenterError):
        await center.observe_tab("target-1", "network")

    await center.observe_tab("target-1", ["network"])
    events = [
        _event(
            "target-1",
            "Network.requestWillBeSent",
            {
                "requestId": "api-1",
                "type": "XHR",
                "request": {"url": "https://api.example.test/v1", "method": "GET"},
            },
        ),
        _event(
            "target-1",
            "Network.responseReceived",
            {
                "requestId": "api-1",
                "type": "XHR",
                "response": {"status": 404},
            },
        ),
        _event(
            "target-1",
            "Network.requestWillBeSent",
            {
                "requestId": "doc-1",
                "type": "Document",
                "request": {"url": "https://example.test/doc", "method": "POST"},
            },
        ),
        _event(
            "target-1",
            "Network.loadingFailed",
            {
                "requestId": "doc-1",
                "canceled": True,
            },
        ),
        _event(
            "target-1",
            "Network.requestServedFromCache",
            {
                "requestId": "doc-1",
            },
        ),
    ]
    for event in events:
        center.record(event)

    page = center.list_network_requests(
        "target-1",
        url_contains="api.example",
        method="get",
        status=404,
        resource_type="xhr",
    )
    assert [item.request_id for item in page.requests] == ["api-1"]
    assert page.requests[0].failed is False

    failed = center.list_network_requests("target-1", method="post")
    assert [item.request_id for item in failed.requests] == ["doc-1"]
    assert failed.requests[0].failed is True
    assert failed.requests[0].canceled is True
    assert failed.requests[0].from_cache is True

    with pytest.raises(ObservationCenterError):
        center.list_network_requests("target-2")
    await center.stop()
    await tabs.stop()


@pytest.mark.asyncio
async def test_network_aggregation_scopes_request_ids_by_target() -> None:
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs)
    await center.observe_tab("target-1", ["network"])
    await center.observe_tab("target-2", ["network"])

    center.record(
        _event(
            "target-1",
            "Network.requestWillBeSent",
            {
                "requestId": "same-id",
                "request": {"url": "https://one.test/", "method": "GET"},
            },
            "session-1",
        )
    )
    center.record(
        _event(
            "target-2",
            "Network.requestWillBeSent",
            {
                "requestId": "same-id",
                "request": {"url": "https://two.test/", "method": "GET"},
            },
            "session-2",
        )
    )

    one = center.list_network_requests("target-1")
    two = center.list_network_requests("target-2")
    assert [item.url for item in one.requests] == ["https://one.test/"]
    assert [item.url for item in two.requests] == ["https://two.test/"]
    await center.stop()
    await tabs.stop()


@pytest.mark.asyncio
async def test_observe_reenables_domains_after_session_replaced() -> None:
    """QA P0-01: detach/reattach replaces sessionId and drops enables;
    observing again must re-enable on the live session, not starve."""
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs)
    await center.observe_tab("target-1", ["network"])
    assert ("Network.enable", {}, "session-1") in client.commands

    # Simulate detach + reattach under a new session id.
    tabs.sessions["target-1"] = "session-2"
    tabs.targets_by_session["session-2"] = "target-1"
    client.commands.clear()

    await center.observe_tab("target-1", ["network"])
    assert ("Network.enable", {}, "session-2") in client.commands
    assert center.sessions["target-1"].session_id == "session-2"


@pytest.mark.asyncio
async def test_stop_observing_after_detach_cleans_local_state() -> None:
    """QA P0-01/P0-05: stopping after detach must not raise or wedge."""
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs)
    await center.observe_tab("target-1", ["network"])

    tabs.sessions.pop("target-1")
    tabs.targets_by_session.pop("session-1", None)

    result = await center.stop_observing_tab("target-1")
    assert result.action == "stopped"
    assert "target-1" not in center.sessions


@pytest.mark.asyncio
async def test_network_data_received_before_response_does_not_crash() -> None:
    """Live-found: dataReceived with no prior lengths must aggregate,
    not raise TypeError and drop the event."""
    client = FakeCDPClient()
    tabs = TabManager(client)
    await tabs.start()
    center = ObservationCenter(tabs)
    await center.observe_tab("target-1", ["network"])

    center.record(
        _event(
            "target-1",
            "Network.dataReceived",
            {"requestId": "r1", "dataLength": 10, "encodedDataLength": 12},
        )
    )
    page = center.list_network_requests("target-1")
    assert page.requests[0].decoded_data_length == 10
    assert page.requests[0].encoded_data_length == 12
