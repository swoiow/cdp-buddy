"""ASGI tests for bundled frontend delivery."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest


pytest.importorskip("beeapi", reason="install cdp-buddy[panel] for ASGI tests")

from cdp_buddy.panel.app import app


class HTTPHarness:
    """Drive one finite HTTP request without a concrete ASGI server."""

    def __init__(self, method: str, path: str) -> None:
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=8)
        self.sent: list[dict[str, Any]] = []
        self.scope = {
            "type": "http",
            "asgi": {"version": "2.0", "spec_version": "2.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": b"",
            "headers": [(b"host", b"127.0.0.1:8622")],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8622),
        }
        self.events.put_nowait({"type": "http.request", "body": b"", "more_body": False})

    async def receive(self) -> dict[str, Any]:
        return await self.events.get()

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int:
        return self.sent[0]["status"]

    def header(self, name: str) -> str:
        expected = name.lower().encode("ascii")
        values = [value for key, value in self.sent[0]["headers"] if key.lower() == expected]
        return values[0].decode("ascii")

    @property
    def body(self) -> bytes:
        return self.sent[1]["body"]


async def test_frontend_index_and_hashed_assets_are_served(running_app):
    index = HTTPHarness("GET", "/")
    await app(index.scope, index.receive, index.send)
    assert index.status == 200
    assert index.header("content-type").startswith("text/html")

    match = re.search(r"assets/[^\"']+", index.body.decode("utf-8"))
    assert match is not None
    asset = HTTPHarness("GET", f"/{match.group(0)}")
    await app(asset.scope, asset.receive, asset.send)
    assert asset.status == 200
    assert asset.header("cache-control") == "public, max-age=31536000, immutable"

    missing = HTTPHarness("GET", "/assets/no-such.js")
    await app(missing.scope, missing.receive, missing.send)
    assert missing.status == 404
    assert b"not_found" in missing.body
