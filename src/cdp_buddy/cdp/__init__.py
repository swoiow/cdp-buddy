"""CDP transport layer: discovery and browser-level WebSocket client."""

from cdp_buddy.cdp.client import (
    CDPCommandError,
    CDPConnectionClosed,
    CDPDiscovery,
    CDPError,
    CDPWebSocketClient,
    TargetInfo,
)


__all__ = [
    "CDPCommandError",
    "CDPConnectionClosed",
    "CDPDiscovery",
    "CDPError",
    "CDPWebSocketClient",
    "TargetInfo",
]
