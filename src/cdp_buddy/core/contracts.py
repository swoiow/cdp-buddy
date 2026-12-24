"""Core contracts for future MCP-facing browser capabilities.

These DTOs are deliberately independent from the MCP transport. They define
stable, AI-facing semantics for multi-tab management, cookie management, and
DOM snapshot querying without exposing raw CDP protocol payloads.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from cells.json.utils import JsonSerializable


class ContractDTO(JsonSerializable):
    """Base for AI-facing DTOs; owns the wire-shape guarantee.

    cells-json's JsonSerializable.to_dict reads __dict__, which slots
    dataclasses do not have, so the shaping lives here instead: field
    names become camelCase, the cookie ``metadata`` wrapper is dropped,
    and nested DTOs/containers convert recursively. Serialization
    itself (to_json) stays with cells-json's UniversalSerializer.
    """

    def to_dict(self) -> dict[str, Any]:
        return {
            _snake_to_camel(name): _contract_value(getattr(self, name))
            for name in self.__dataclass_fields__  # type: ignore[attr-defined]
            if name != "metadata"
        }


def _snake_to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.title() for part in tail)


def _contract_value(value: Any) -> Any:
    if isinstance(value, ContractDTO):
        return value.to_dict()
    if isinstance(value, dict):
        return {key: _contract_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_contract_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class TabSummary(ContractDTO):
    """Public identity of a browser tab target."""

    target_id: str
    type: str
    title: str
    url: str
    attached: bool
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class TabCommandResult(ContractDTO):
    """Result of a tab mutation command."""

    target_id: str
    success: bool
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class ChromeCandidate(ContractDTO):
    """One locally discovered Chrome-compatible executable candidate."""

    path: str
    source: str
    executable: bool


@dataclass(frozen=True, slots=True)
class ChromeDiscoveryResult(ContractDTO):
    """Result of local Chrome discovery.

    The suggested profile directory is advisory only. Creating the directory
    and starting Chrome remain explicit launch-time actions.
    """

    platform: str
    candidates: tuple[ChromeCandidate, ...]
    selected: str | None
    suggested_profile_dir: str | None


@dataclass(frozen=True, slots=True)
class ChromeLaunchResult(ContractDTO):
    """Result of starting a dedicated Chrome debugging instance."""

    executable: str
    profile_dir: str
    host: str
    port: int
    chrome_origin: str
    dynamic_port: bool
    headless: bool
    pid: int


@dataclass(frozen=True, slots=True)
class TabEvent(ContractDTO):
    """A protocol event attributed to one attached tab."""

    target_id: str
    session_id: str
    method: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ObservationSession(ContractDTO):
    """Semantic observation state for one attached tab.

    Domains are capability names, not raw CDP domain names. The observation
    center owns the mapping and never exposes enable/disable commands.
    """

    target_id: str
    session_id: str
    domains: tuple[str, ...]
    created_at: float


@dataclass(frozen=True, slots=True)
class ObservationCommandResult(ContractDTO):
    """Result of starting or stopping semantic observation."""

    target_id: str
    domains: tuple[str, ...]
    action: str
    success: bool


@dataclass(frozen=True, slots=True)
class NetworkRequestSummary(ContractDTO):
    """Bounded, request-level projection of Network.* lifecycle events."""

    request_id: str
    target_id: str
    first_seq: int
    last_seq: int
    url: str
    method: str
    status: int | None = None
    resource_type: str | None = None
    from_cache: bool = False
    encoded_data_length: int | None = None
    decoded_data_length: int | None = None
    failed: bool = False
    blocked: bool = False
    canceled: bool = False


@dataclass(frozen=True, slots=True)
class CookieMetadata(ContractDTO):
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
class CookieRecord(ContractDTO):
    """Full cookie representation, including its value.

    Upper layers must explicitly request this shape; metadata-only output is
    the safe default.
    """

    metadata: CookieMetadata
    value: str


@dataclass(frozen=True, slots=True)
class CookieMutationResult(ContractDTO):
    """Result of setting or deleting cookies."""

    changed: bool
    count: int


@dataclass(frozen=True, slots=True)
class DomQueryNode(ContractDTO):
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
class DomQueryResult(ContractDTO):
    """A bounded, semantic result for a DOM query."""

    document_url: str
    title: str | None
    nodes: tuple[DomQueryNode, ...]
    total_matches: int


@dataclass(frozen=True, slots=True)
class DomSearchNode(ContractDTO):
    """One bounded node projection from a native selector search."""

    index: int
    tag_name: str = ""
    id: str = ""
    class_name: str = ""
    text: str = ""
    href: str = ""
    type: str = ""
    value: str = ""
    name: str = ""


@dataclass(frozen=True, slots=True)
class DomSearchError(ContractDTO):
    """Structured failure for one DOM selector search stage."""

    stage: str
    message: str
    exception_type: str | None = None
    cdp_code: int | None = None
    cdp_data: Any | None = None


@dataclass(frozen=True, slots=True)
class DomSearchResult(ContractDTO):
    """A bounded CSS/XPath selector search result.

    The search executes in the page via document.querySelectorAll or
    document.evaluate. Chrome remains the DOM truth source; this DTO never
    exposes a second parsed DOM tree.
    """

    selector: str
    engine: str
    nodes: tuple[DomSearchNode, ...] = ()
    total_matches: int = 0
    error: DomSearchError | None = None


@dataclass(frozen=True, slots=True)
class DomLink(ContractDTO):
    """A link extracted from a DOM snapshot."""

    node_index: int
    href: str
    text: str | None = None
    clickable: bool = False
    target: str | None = None
    rel: str | None = None
    document_url: str = ""


@dataclass(frozen=True, slots=True)
class DomForm(ContractDTO):
    """A form extracted from a DOM snapshot."""

    node_index: int
    action: str | None
    method: str
    fields: tuple[DomFormField, ...] = ()
    document_url: str = ""


@dataclass(frozen=True, slots=True)
class DomFormField(ContractDTO):
    """A form control extracted from a DOM snapshot."""

    node_index: int
    name: str | None
    field_type: str
    value: str | None = None
    required: bool = False
    disabled: bool = False
    label: str | None = None


@dataclass(frozen=True, slots=True)
class DomTextSummary(ContractDTO):
    """A bounded textual view of one snapshot document."""

    document_url: str
    title: str | None
    text: str
    total_text_length: int


@dataclass(frozen=True, slots=True)
class AccessibilityNode(ContractDTO):
    """A bounded semantic node from the accessibility tree."""

    node_id: str
    role: str
    name: str | None = None
    value: str | None = None
    description: str | None = None
    clickable: bool = False
    focusable: bool = False
    children: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AccessibilityTreeResult(ContractDTO):
    """A bounded accessibility-tree view for one document."""

    document_url: str
    nodes: tuple[AccessibilityNode, ...]
    total_nodes: int


@dataclass(frozen=True, slots=True)
class DomSemanticResult(ContractDTO):
    """A bounded semantic view over one or more snapshot documents."""

    items: tuple[Any, ...]
    total_matches: int
    document_urls: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NetworkRequestPage(ContractDTO):
    """One bounded page of aggregated network requests."""

    requests: tuple[NetworkRequestSummary, ...]
    total_matching: int
    next_since_seq: int | None


@dataclass(frozen=True, slots=True)
class ScriptEvaluationResult(ContractDTO):
    """Result of one JavaScript evaluation.

    `error` is a bounded exception summary. It deliberately does not expose
    raw Runtime.ExceptionDetails or remote-object payloads.
    """

    value: Any = None
    error: ScriptExceptionSummary | None = None


@dataclass(frozen=True, slots=True)
class ScriptExceptionSummary(ContractDTO):
    """Bounded summary of a Runtime.evaluate exception."""

    message: str
    exception_type: str | None = None
    line_number: int | None = None
    column_number: int | None = None
    url: str | None = None
    stack_frames: tuple[ScriptStackFrame, ...] = ()


@dataclass(frozen=True, slots=True)
class ScriptStackFrame(ContractDTO):
    """One bounded stack frame from a JavaScript exception."""

    function_name: str
    url: str
    line_number: int
    column_number: int


@dataclass(frozen=True, slots=True)
class SelectorWaitResult(ContractDTO):
    """Result of a bounded CSS/XPath selector wait."""

    found: bool
    selector: str
    engine: str
    match_count: int
    timed_out: bool = False
    error: DomSearchError | None = None


@dataclass(frozen=True, slots=True)
class InputActionResult(ContractDTO):
    """Result of one trusted Input-domain action on a tab."""

    action: str
    success: bool
    selector: str | None = None
    x: float | None = None
    y: float | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class PageDigest(ContractDTO):
    """One bounded observation: page state plus actionable surface.

    Links/forms/actionable entries are already token-trimmed projections
    (text+href, field selectors, button selectors), not raw DOM nodes.
    """

    url: str
    title: str
    ready_state: str
    text: str
    links: tuple[dict[str, Any], ...] = ()
    forms: tuple[dict[str, Any], ...] = ()
    actionable: tuple[dict[str, Any], ...] = ()
    frames: tuple[dict[str, Any], ...] = ()
    issues: tuple[ConsoleIssue, ...] = ()
    failed_requests: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class StepResult(ContractDTO):
    """Compact per-step outcome inside a scenario sequence."""

    index: int
    action: str
    success: bool
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class RunStepsResult(ContractDTO):
    """Scenario sequence outcome plus one final bounded digest."""

    steps: tuple[StepResult, ...]
    digest: PageDigest | None = None
    diff: DigestDiff | None = None


@dataclass(frozen=True, slots=True)
class FillFormResult(ContractDTO):
    """Form-fill outcome plus one bounded digest of the resulting page."""

    filled: tuple[str, ...]
    submitted: bool
    digest: PageDigest | None = None
    verified: bool = False


@dataclass(frozen=True, slots=True)
class ConsoleIssue(ContractDTO):
    """One bounded console/log/exception projection entry."""

    level: str
    text: str
    source: str


@dataclass(frozen=True, slots=True)
class DigestDiff(ContractDTO):
    """What changed between two page digests; unchanged parts omitted."""

    url: str | None = None
    title: str | None = None
    text: str | None = None
    links_added: tuple[str, ...] = ()
    links_removed: tuple[str, ...] = ()
    actionable_added: tuple[str, ...] = ()
    actionable_removed: tuple[str, ...] = ()
    new_issues: tuple[ConsoleIssue, ...] = ()
    new_failed_requests: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ExtractListResult(ContractDTO):
    """Structured rows extracted from repeated elements in one call."""

    selector: str
    count: int
    items: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class ChromeStopResult(ContractDTO):
    """Result of stopping the owned Chrome process."""

    stopped: bool
    running: bool
    return_code: int | None = None


@dataclass(frozen=True, slots=True)
class ConnectResult(ContractDTO):
    """Result of connecting to the browser endpoint."""

    connected: bool
    reused: bool
    chrome_origin: str


@dataclass(frozen=True, slots=True)
class ExpressionWaitResult(ContractDTO):
    """Truthy value observed by wait_for_expression."""

    value: Any = None
