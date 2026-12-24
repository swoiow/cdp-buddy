"""Tests for multi-tab management."""

from __future__ import annotations

import asyncio

import pytest

from cdp_buddy.core.contracts import TabEvent
from cdp_buddy.core.tabs import TabManager, TabManagerError
from tests.support.fake_cdp import FakeCDPClient


@pytest.mark.asyncio
async def test_tab_manager_lists_attaches_and_routes_events() -> None:
    client = FakeCDPClient()
    manager = TabManager(client)
    received: list[TabEvent] = []
    manager.on_event(received.append)

    await manager.start()
    tabs = manager.list_tabs()
    assert [tab.target_id for tab in tabs] == ["target-1", "target-2"]
    assert all(not tab.attached for tab in tabs)

    attached = await manager.attach_tab("target-1")
    assert attached.success is True
    assert attached.session_id == "session-1"
    assert manager.list_tabs()[0].attached is True

    await client.events.put(
        {
            "sessionId": "session-1",
            "method": "Network.requestWillBeSent",
            "params": {"requestId": "r1"},
        }
    )
    await asyncio.sleep(0)
    assert [(event.target_id, event.method) for event in received] == [
        ("target-1", "Network.requestWillBeSent")
    ]

    await manager.stop()
    assert manager.sessions == {}
    assert ("Target.detachFromTarget", {"sessionId": "session-1"}, None) in client.commands


@pytest.mark.asyncio
async def test_tab_manager_mutations_and_unknown_target_errors() -> None:
    client = FakeCDPClient()
    manager = TabManager(client)
    await manager.start()

    created = await manager.create_tab("https://example.test/new")
    assert created.success is True
    assert ("Target.createTarget", {"url": "https://example.test/new"}, None) in client.commands

    activated = await manager.activate_tab("target-2")
    assert activated.success is True

    await manager.attach_tab("target-1")
    closed = await manager.close_tab("target-1")
    assert closed.success is True
    assert manager.sessions == {}

    with pytest.raises(TabManagerError):
        await manager.activate_tab("does-not-exist")
    await manager.stop()


@pytest.mark.asyncio
async def test_tab_manager_updates_registry_from_target_events() -> None:
    client = FakeCDPClient()
    manager = TabManager(client)
    await manager.start()
    await manager.attach_tab("target-1")

    await client.events.put(
        {
            "method": "Target.targetInfoChanged",
            "params": {
                "targetInfo": {
                    "targetId": "target-1",
                    "type": "page",
                    "title": "Changed",
                    "url": "https://example.test/changed",
                }
            },
        }
    )
    await client.events.put(
        {
            "method": "Target.detachedFromTarget",
            "params": {"sessionId": "session-1"},
        }
    )
    await asyncio.sleep(0)
    assert manager.list_tabs()[0].title == "Changed"
    assert manager.list_tabs()[0].attached is False
    await manager.stop()


@pytest.mark.asyncio
async def test_tab_manager_send_to_tab_requires_attached_session() -> None:
    client = FakeCDPClient()
    manager = TabManager(client)
    await manager.start()
    with pytest.raises(TabManagerError):
        await manager.send_to_tab("session-missing", "Network.enable")
    await manager.stop()


@pytest.mark.asyncio
async def test_tab_manager_event_pump_survives_listener_error() -> None:
    client = FakeCDPClient()
    manager = TabManager(client)
    received: list[str] = []

    async def failing_listener(event: TabEvent) -> None:
        raise RuntimeError("listener failure")

    async def collecting_listener(event: TabEvent) -> None:
        received.append(event.method)

    manager.on_event(collecting_listener)
    manager.on_event(failing_listener)
    await manager.start()
    await manager.attach_tab("target-1")

    await client.events.put(
        {
            "sessionId": "session-1",
            "method": "Network.requestWillBeSent",
            "params": {"requestId": "r1"},
        }
    )
    await asyncio.sleep(0)
    await client.events.put(
        {
            "sessionId": "session-1",
            "method": "Network.responseReceived",
            "params": {"requestId": "r1"},
        }
    )
    await asyncio.sleep(0)

    assert received == ["Network.requestWillBeSent", "Network.responseReceived"]
    await manager.stop()


@pytest.mark.asyncio
async def test_concurrent_attach_reuses_one_flat_session() -> None:
    class DelayedClient(FakeCDPClient):
        async def send(self, method, params=None, *, session_id=None):
            if method == "Target.attachToTarget":
                await asyncio.sleep(0)
            return await super().send(method, params, session_id=session_id)

    client = DelayedClient()
    manager = TabManager(client)
    await manager.start()
    try:
        results = await asyncio.gather(*(manager.attach_tab("target-1") for _ in range(16)))
        assert {result.session_id for result in results} == {"session-1"}
        assert manager.sessions == {"target-1": "session-1"}
        assert manager.targets_by_session == {"session-1": "target-1"}
        assert sum(cmd[0] == "Target.attachToTarget" for cmd in client.commands) == 1
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_late_detach_does_not_remove_current_session() -> None:
    client = FakeCDPClient()
    manager = TabManager(client)
    await manager.start()
    try:
        await manager.attach_tab("target-1")
        await client.events.put(
            {
                "method": "Target.attachedToTarget",
                "params": {"targetInfo": {"targetId": "target-1"}, "sessionId": "replacement"},
            }
        )
        await asyncio.sleep(0)
        await client.events.put(
            {
                "method": "Target.detachedFromTarget",
                "params": {"sessionId": "session-1"},
            }
        )
        await asyncio.sleep(0)
        assert manager.sessions == {"target-1": "replacement"}
        assert manager.targets_by_session == {"replacement": "target-1"}
    finally:
        await manager.stop()
