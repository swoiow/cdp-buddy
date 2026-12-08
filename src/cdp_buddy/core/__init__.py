"""Decoupled core capabilities shared by future MCP and panel consumers."""

from cdp_buddy.core.contracts import (
    CookieMetadata,
    CookieMutationResult,
    CookieRecord,
    DomQueryNode,
    DomQueryResult,
    TabCommandResult,
    TabEvent,
    TabSummary,
)
from cdp_buddy.core.cookies import CookieManager, CookieManagerSettings
from cdp_buddy.core.dom_query import DomQueryEngine, DomQuerySettings
from cdp_buddy.core.tabs import TabManager


__all__ = [
    "CookieManager",
    "CookieManagerSettings",
    "CookieMetadata",
    "CookieMutationResult",
    "CookieRecord",
    "DomQueryEngine",
    "DomQueryNode",
    "DomQueryResult",
    "DomQuerySettings",
    "TabCommandResult",
    "TabEvent",
    "TabManager",
    "TabSummary",
]
