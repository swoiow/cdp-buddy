"""Shared application lifecycle for ASGI integration tests."""

from __future__ import annotations

import pytest_asyncio


@pytest_asyncio.fixture(loop_scope="session", scope="session")
async def running_app():
    """Start the optional Bee application only for panel integration tests."""
    from cdp_buddy.panel.app import app

    await app.start()
    try:
        yield app
    finally:
        await app.stop()
