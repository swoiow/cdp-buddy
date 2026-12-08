"""Core contracts for future MCP-facing browser capabilities.

These DTOs are deliberately independent from the MCP transport. They define
stable, AI-facing semantics for multi-tab management, cookie management, and
DOM snapshot querying without exposing raw CDP protocol payloads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class TabSummary:
    """Public identity of a browser tab target."""

    target_id: str
    type: str
    title: str
    url: str
    attached: bool
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class TabCommandResult:
    """Result of a tab mutation command."""

    target_id: str
    success: bool
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class TabEvent:
    """A protocol event attributed to one attached tab."""

    target_id: str
    session_id: str
    method: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CookieMetadata:
    """Non-sensitive representation of a browser cookie."""

    name: str
    domain: str
    path: str
    secure: bool
    http_only: bool
    same_site: str | None
    session: bool
    expires: float | None
    partitioned: bool = False


@dataclass(frozen=True, slots=True)
class CookieRecord:
    """Full cookie representation, including its value.

    Upper layers must explicitly request this shape; metadata-only output is
    the safe default.
    """

    metadata: CookieMetadata
    value: str


@dataclass(frozen=True, slots=True)
class CookieMutationResult:
    """Result of setting or deleting cookies."""

    changed: bool
    count: int


@dataclass(frozen=True, slots=True)
class DomQueryNode:
    """A semantic node extracted from a DOM snapshot."""

    node_index: int
    node_type: int
    node_name: str
    text: str | None = None
    attributes: dict[str, str | None] = field(default_factory=dict)
    backend_node_id: int | None = None
    clickable: bool = False
    children: tuple[int, ...] = ()
    frame_id: str | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """Return the stable upper-layer representation."""
        return {
            "nodeIndex": self.node_index,
            "nodeType": self.node_type,
            "nodeName": self.node_name,
            "text": self.text,
            "attributes": self.attributes,
            "backendNodeId": self.backend_node_id,
            "clickable": self.clickable,
            "children": list(self.children),
            "frameId": self.frame_id,
        }


@dataclass(frozen=True, slots=True)
class DomQueryResult:
    """A bounded, semantic result for a DOM query."""

    document_url: str
    title: str | None
    nodes: tuple[DomQueryNode, ...]
    total_matches: int
