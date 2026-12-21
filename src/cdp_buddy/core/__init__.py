"""Decoupled core capabilities shared by future MCP and panel consumers."""

from cdp_buddy.core.chrome_discovery import ChromeDiscovery
from cdp_buddy.core.chrome_launcher import ChromeLaunchError, ChromeLauncher
from cdp_buddy.core.contracts import (
    ChromeCandidate,
    ChromeDiscoveryResult,
    ContractDTO,
    CookieMetadata,
    CookieMutationResult,
    CookieRecord,
    DomQueryNode,
    DomQueryResult,
    DomSearchError,
    DomSearchNode,
    DomSearchResult,
    FillFormResult,
    InputActionResult,
    PageDigest,
    RunStepsResult,
    ScriptEvaluationResult,
    ScriptExceptionSummary,
    ScriptStackFrame,
    SelectorWaitResult,
    TabCommandResult,
    TabEvent,
    TabSummary,
)
from cdp_buddy.core.cookies import CookieManager, CookieManagerSettings
from cdp_buddy.core.dom_query import DomQueryEngine, DomQuerySettings
from cdp_buddy.core.input import InputDriver, InputDriverError
from cdp_buddy.core.scenario import ScenarioDriver, ScenarioError
from cdp_buddy.core.tabs import TabManager


__all__ = [
    "ChromeCandidate",
    "ChromeDiscovery",
    "ChromeDiscoveryResult",
    "CookieManager",
    "CookieManagerSettings",
    "CookieMetadata",
    "CookieMutationResult",
    "CookieRecord",
    "DomQueryEngine",
    "DomQueryNode",
    "DomQueryResult",
    "DomQuerySettings",
    "DomSearchError",
    "DomSearchNode",
    "DomSearchResult",
    "FillFormResult",
    "InputActionResult",
    "InputDriver",
    "PageDigest",
    "RunStepsResult",
    "ScenarioDriver",
    "ScenarioError",
    "InputDriverError",
    "ScriptEvaluationResult",
    "ScriptExceptionSummary",
    "ScriptStackFrame",
    "SelectorWaitResult",
    "TabCommandResult",
    "TabEvent",
    "TabManager",
    "TabSummary",
]
