"""Regression coverage for Bee ASGI route matching."""

from __future__ import annotations

import pytest


pytest.importorskip("beeapi", reason="install cdp-buddy[panel] for ASGI tests")

from cdp_buddy.panel.app import app


def test_assets_route_matches_filename_with_dot() -> None:
    route = next(item for item in app._router.routes if item.path.startswith("/assets/"))
    assert route.regex.fullmatch("/assets/index-BtFvFxhV.js") is not None
