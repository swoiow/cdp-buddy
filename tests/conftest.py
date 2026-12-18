"""Shared application lifecycle for ASGI integration tests."""

from __future__ import annotations

import pytest_asyncio

from cdp_buddy.panel.app import app


@pytest_asyncio.fixture(loop_scope="session", scope="session")
async def running_app():
    """Start the Bee application once for all tests in this session."""

    await app.start()
    yield app
    await app.stop()
