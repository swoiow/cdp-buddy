"""Query engine for CDP DOMSnapshot results.

The engine keeps Chrome as the single source of DOM truth. It accepts
DOMSnapshot.captureSnapshot output, resolves its string table and node indexes,
and returns bounded semantic query results. It never parses raw HTML.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.contracts import (
    AccessibilityNode,
    AccessibilityTreeResult,
    DomForm,
    DomFormField,
    DomLink,
    DomQueryNode,
    DomQueryResult,
    DomSemanticResult,
    DomTextSummary,
)
from cdp_buddy.tracing import traced


class DomQueryError(CDPError):
    """Raised when a snapshot or query is malformed."""


@dataclass(frozen=True, slots=True)
class DomQuerySettings:
    """Limits for snapshot queries."""

    max_result_nodes: int = 100
    max_text_length: int = 500
    max_semantic_items: int = 100
    max_accessibility_nodes: int = 200


@dataclass(slots=True)
class SnapshotNode:
    """Internal resolved node from a DOMSnapshot document."""

    index: int
    node_type: int
    node_name: str
    text: str | None
    attributes: dict[str, str | None]
    backend_node_id: int | None
    clickable: bool
    children: tuple[int, ...]
    frame_id: str | None


@dataclass(slots=True)
class DomSnapshotIndex:
    """Resolved nodes and document metadata for one document."""

    document_url: str
    title: str | None
    frame_id: str | None
    nodes: list[SnapshotNode]


class _SnapshotStringResolver:
    """Resolve DOMSnapshot string indexes against one string table."""

    def __init__(self, strings: Sequence[Any]) -> None:
        self.strings = strings

    def resolve(self, index: Any) -> str:
        if index is None:
            return ""
        if isinstance(index, int):
            if index < 0:
                return ""
            if index >= len(self.strings):
                raise DomQueryError("snapshot string index is out of range")
            return str(self.strings[index])
        if isinstance(index, list):
            return "".join(self.resolve(item) for item in index)
        return str(index)


class DomQueryEngine:
    """Build semantic queries over resolved DOMSnapshot documents."""

    def __init__(self, settings: DomQuerySettings | None = None) -> None:
        self.settings = settings or DomQuerySettings()

    def capture_params(
        self,
        *,
        include_dom_rects: bool = True,
        include_paint_order: bool = False,
    ) -> dict[str, Any]:
        """Return the CDP parameters used for semantic capture."""
        return {
            "computedStyles": [],
            "includeDOMRects": include_dom_rects,
            "includePaintOrder": include_paint_order,
        }

    @traced
    def resolve_snapshot(self, snapshot: Mapping[str, Any]) -> list[DomSnapshotIndex]:
        """Resolve all documents in a captureSnapshot result."""
        documents = snapshot.get("documents")
        if not isinstance(documents, list):
            raise DomQueryError("snapshot is missing documents")
        strings = snapshot.get("strings", [])
        if not isinstance(strings, list):
            raise DomQueryError("snapshot is missing strings")
        if not documents:
            raise DomQueryError("snapshot contains no documents")

        indexes: list[DomSnapshotIndex] = []
        for document in documents:
            if not isinstance(document, Mapping):
                raise DomQueryError("snapshot document is malformed")
            indexes.append(self._resolve_document(document, strings))
        return indexes

    @traced
    def query(
        self,
        indexes: Sequence[DomSnapshotIndex],
        *,
        tag: str | None = None,
        attribute_name: str | None = None,
        attribute_value: str | None = None,
        text_contains: str | None = None,
        clickable_only: bool = False,
        document_url: str | None = None,
    ) -> list[DomQueryResult]:
        """Query resolved documents with a bounded result set."""
        if tag is not None and tag and not tag.isalnum():
            raise DomQueryError("tag query must be a simple element name")
        if attribute_name is not None and not attribute_name:
            raise DomQueryError("attribute name must not be empty")
        if text_contains is not None and not text_contains:
            raise DomQueryError("text query must not be empty")

        results: list[DomQueryResult] = []
        for index in indexes:
            if document_url is not None and index.document_url != document_url:
                continue
            matched = self._matching_nodes(
                index,
                tag=tag,
                attribute_name=attribute_name,
                attribute_value=attribute_value,
                text_contains=text_contains,
                clickable_only=clickable_only,
            )
            bounded = tuple(
                DomQueryNode(
                    node_index=node.index,
                    node_type=node.node_type,
                    node_name=node.node_name,
                    text=self._bounded_text(node.text),
                    attributes=node.attributes,
                    backend_node_id=node.backend_node_id,
                    clickable=node.clickable,
                    children=node.children,
                    frame_id=node.frame_id,
                )
                for node in matched[: self.settings.max_result_nodes]
            )
            results.append(
                DomQueryResult(
                    document_url=index.document_url,
                    title=index.title,
                    nodes=bounded,
                    total_matches=len(matched),
                )
            )
        return results

    @traced
    def list_links(
        self,
        indexes: Sequence[DomSnapshotIndex],
        *,
        document_url: str | None = None,
        contains: str | None = None,
    ) -> DomSemanticResult:
        """Extract a bounded list of links from DOMSnapshot indexes."""
        links: list[DomLink] = []
        document_urls: list[str] = []
        needle = contains.lower() if contains else None
        for index in indexes:
            if document_url is not None and index.document_url != document_url:
                continue
            if any(node.node_type == 1 and node.node_name.lower() == "a" for node in index.nodes):
                document_urls.append(index.document_url)
            for node in index.nodes:
                if node.node_type != 1 or node.node_name.lower() != "a":
                    continue
                href = node.attributes.get("href") or ""
                text = self._bounded_text(node.text)
                if (
                    needle
                    and needle not in href.lower()
                    and (text is None or needle not in text.lower())
                ):
                    continue
                links.append(
                    DomLink(
                        node_index=node.index,
                        href=href,
                        text=text,
                        clickable=node.clickable,
                        target=node.attributes.get("target"),
                        rel=node.attributes.get("rel"),
                        document_url=index.document_url,
                    )
                )
        total = len(links)
        return DomSemanticResult(
            items=tuple(links[: self.settings.max_semantic_items]),
            total_matches=total,
            document_urls=tuple(document_urls),
        )

    @traced
    def list_forms(
        self,
        indexes: Sequence[DomSnapshotIndex],
        *,
        document_url: str | None = None,
    ) -> DomSemanticResult:
        """Extract a bounded list of forms and controls from snapshot indexes."""
        forms: list[DomForm] = []
        document_urls: list[str] = []
        for index in indexes:
            if document_url is not None and index.document_url != document_url:
                continue
            if any(
                node.node_type == 1 and node.node_name.lower() == "form" for node in index.nodes
            ):
                document_urls.append(index.document_url)
            for node in index.nodes:
                if node.node_type != 1 or node.node_name.lower() != "form":
                    continue
                fields = tuple(
                    DomFormField(
                        node_index=child.index,
                        name=child.attributes.get("name"),
                        field_type=(
                            child.attributes.get("type")
                            or ("textarea" if child.node_name.lower() == "textarea" else "text")
                        ).lower(),
                        value=self._bounded_text(child.attributes.get("value")),
                        required=child.attributes.get("required") is not None,
                        disabled=child.attributes.get("disabled") is not None,
                        label=self._bounded_text(child.text),
                    )
                    for child in self._descendants(index, node)
                    if child.node_type == 1
                    and child.node_name.lower() in {"input", "textarea", "select"}
                )
                forms.append(
                    DomForm(
                        node_index=node.index,
                        action=node.attributes.get("action"),
                        method=(node.attributes.get("method") or "get").lower(),
                        fields=fields,
                        document_url=index.document_url,
                    )
                )
        total = len(forms)
        return DomSemanticResult(
            items=tuple(forms[: self.settings.max_semantic_items]),
            total_matches=total,
            document_urls=tuple(document_urls),
        )

    def _resolve_document(
        self,
        document: Mapping[str, Any],
        strings: Sequence[Any],
    ) -> DomSnapshotIndex:
        """Resolve one DocumentSnapshot (real DOMSnapshot wire shape).

        NodeTreeSnapshot arrays are parallel to node index: ``attributes``
        holds one flat [nameIndex, valueIndex, ...] row per node (empty
        when the node has none), ``nodeValue`` one string-table index per
        node (-1 = none), and parentage comes from ``parentIndex``.
        """
        nodes_table = document.get("nodes", {})
        if not isinstance(nodes_table, Mapping):
            raise DomQueryError("snapshot document nodes is malformed")

        node_types = nodes_table.get("nodeType", [])
        node_names = nodes_table.get("nodeName", [])
        node_values = nodes_table.get("nodeValue", [])
        parent_indexes = nodes_table.get("parentIndex", [])
        backend_node_ids = nodes_table.get("backendNodeId", [])
        attributes = nodes_table.get("attributes", [])
        clickable = nodes_table.get("isClickable", {}).get("index", [])
        layout = document.get("layout", {})
        if not isinstance(layout, Mapping):
            layout = {}

        for field_name, value in (
            ("nodeType", node_types),
            ("nodeName", node_names),
            ("nodeValue", node_values),
            ("parentIndex", parent_indexes),
            ("attributes", attributes),
            ("isClickable.index", clickable),
        ):
            if not isinstance(value, list):
                raise DomQueryError(f"snapshot {field_name} data is malformed")

        resolve_string = _SnapshotStringResolver(strings).resolve
        attribute_map = self._resolve_attributes(attributes, resolve_string)
        child_rows: dict[int, list[int]] = {}
        for position, parent in enumerate(parent_indexes):
            if isinstance(parent, int) and parent >= 0:
                child_rows.setdefault(parent, []).append(position)
        layout_text = self._resolve_layout_text(layout, resolve_string)

        raw_text: dict[int, str] = {}
        for position, value_index in enumerate(node_values):
            if isinstance(value_index, int) and value_index >= 0:
                raw_text[position] = resolve_string(value_index)

        def descendant_text(position: int) -> str | None:
            parts: list[str] = []
            stack = list(child_rows.get(position, ()))
            while stack:
                child = stack.pop(0)
                if child in raw_text:
                    parts.append(raw_text[child])
                stack[0:0] = child_rows.get(child, ())
            joined = " ".join(part.strip() for part in parts if part.strip())
            return joined or None

        nodes: list[SnapshotNode] = []
        for position, node_type in enumerate(node_types):
            node_type = int(node_type)
            if node_type == 3:
                text = raw_text.get(position)
            else:
                text = descendant_text(position) or layout_text.get(position)
            nodes.append(
                SnapshotNode(
                    index=position,
                    node_type=node_type,
                    node_name=(
                        resolve_string(node_names[position]) if position < len(node_names) else ""
                    ),
                    text=text,
                    attributes=attribute_map.get(position, {}),
                    backend_node_id=(
                        int(backend_node_ids[position])
                        if position < len(backend_node_ids)
                        else None
                    ),
                    clickable=position in clickable,
                    children=tuple(child_rows.get(position, ())),
                    frame_id=None,
                )
            )

        return DomSnapshotIndex(
            document_url=resolve_string(document.get("documentURL")),
            title=resolve_string(document.get("title")) or None,
            frame_id=resolve_string(document.get("frameId")) or None,
            nodes=nodes,
        )

    @staticmethod
    def _resolve_attributes(
        attributes: Sequence[Any],
        resolve_string: Any,
    ) -> dict[int, dict[str, str | None]]:
        resolved: dict[int, dict[str, str | None]] = {}
        for node_index, row in enumerate(attributes):
            if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
                raise DomQueryError("snapshot attribute row is malformed")
            if len(row) % 2:
                raise DomQueryError("snapshot attribute row is malformed")
            values: dict[str, str | None] = {}
            for offset in range(0, len(row), 2):
                values[resolve_string(row[offset])] = resolve_string(row[offset + 1])
            if values:
                resolved[node_index] = values
        return resolved

    @staticmethod
    def _resolve_layout_text(
        layout: Mapping[str, Any],
        resolve_string: Any,
    ) -> dict[int, str]:
        node_indexes = layout.get("nodeIndex", [])
        texts = layout.get("text", [])
        if not isinstance(node_indexes, list) or not isinstance(texts, list):
            return {}
        resolved: dict[int, str] = {}
        for position, node_index in enumerate(node_indexes):
            if position < len(texts) and isinstance(texts[position], int) and texts[position] >= 0:
                resolved[int(node_index)] = resolve_string(texts[position])
        return resolved

    def _matching_nodes(
        self,
        index: DomSnapshotIndex,
        *,
        tag: str | None,
        attribute_name: str | None,
        attribute_value: str | None,
        text_contains: str | None,
        clickable_only: bool,
    ) -> list[SnapshotNode]:
        matches: list[SnapshotNode] = []
        lowered_text = text_contains.lower() if text_contains is not None else None
        for node in index.nodes:
            if node.node_type != 1:
                continue
            if tag is not None and node.node_name.lower() != tag.lower():
                continue
            if attribute_name is not None:
                actual = node.attributes.get(attribute_name)
                if actual is None:
                    continue
                if attribute_value is not None and actual != attribute_value:
                    continue
            if text_contains is not None and (
                node.text is None or lowered_text not in node.text.lower()
            ):
                continue
            if clickable_only and not node.clickable:
                continue
            matches.append(node)
        return matches

    def list_text_summary(
        self,
        indexes: Sequence[DomSnapshotIndex],
        *,
        document_url: str | None = None,
        max_length: int | None = None,
    ) -> list[DomTextSummary]:
        """Return a bounded text view for each resolved document."""
        if max_length is not None and max_length <= 0:
            raise DomQueryError("max_length must be positive")
        limit = max_length or self.settings.max_text_length
        summaries: list[DomTextSummary] = []
        for index in indexes:
            if document_url is not None and index.document_url != document_url:
                continue
            chunks: list[str] = []
            for node in index.nodes:
                if node.node_type == 3 and node.text:
                    chunks.append(node.text)
            text = " ".join(chunk.strip() for chunk in chunks if chunk.strip())
            summaries.append(
                DomTextSummary(
                    document_url=index.document_url,
                    title=index.title,
                    text=text[:limit],
                    total_text_length=len(text),
                )
            )
        return summaries

    def extract_accessibility_tree(
        self,
        accessibility_snapshot: Mapping[str, Any],
        *,
        document_url: str,
        max_depth: int = 3,
    ) -> AccessibilityTreeResult:
        """Extract a bounded a11y view from Accessibility.getFullAXTree."""
        if max_depth <= 0:
            raise DomQueryError("max_depth must be positive")
        raw_nodes = accessibility_snapshot.get("nodes")
        if not isinstance(raw_nodes, list):
            raise DomQueryError("accessibility snapshot is missing nodes")

        nodes: list[AccessibilityNode] = []
        by_id: dict[str, AccessibilityNode] = {}
        parent_by_child: dict[str, str] = {}
        for raw in raw_nodes:
            if not isinstance(raw, Mapping):
                continue
            node_id = str(raw.get("nodeId", ""))
            if not node_id:
                continue
            properties = {
                str(item.get("name")): item.get("value", {}).get("value")
                for item in raw.get("properties", [])
                if isinstance(item, Mapping) and isinstance(item.get("value"), Mapping)
            }
            node = AccessibilityNode(
                node_id=node_id,
                role=str(raw.get("role", {}).get("value", "unknown")),
                name=self._bounded_text(raw.get("name", {}).get("value")),
                value=self._bounded_text(raw.get("value", {}).get("value")),
                description=self._bounded_text(raw.get("description", {}).get("value")),
                clickable=bool(properties.get("clickable")),
                focusable=bool(properties.get("focusable")),
                children=tuple(str(child) for child in raw.get("childIds", [])),
            )
            nodes.append(node)
            by_id[node_id] = node
            for child_id in node.children:
                parent_by_child.setdefault(child_id, node_id)

        bounded_nodes: list[AccessibilityNode] = []
        for node in nodes:
            if self._depth(node.node_id, parent_by_child) > max_depth:
                continue
            children = tuple(
                child_id
                for child_id in node.children
                if self._depth(child_id, parent_by_child) <= max_depth
            )
            bounded_nodes.append(
                AccessibilityNode(
                    node_id=node.node_id,
                    role=node.role,
                    name=node.name,
                    value=node.value,
                    description=node.description,
                    clickable=node.clickable,
                    focusable=node.focusable,
                    children=children,
                )
            )
            if len(bounded_nodes) >= self.settings.max_accessibility_nodes:
                break
        return AccessibilityTreeResult(
            document_url=document_url,
            nodes=tuple(bounded_nodes),
            total_nodes=len(nodes),
        )

    @staticmethod
    def _depth(node_id: str, parent_by_child: Mapping[str, str]) -> int:
        depth = 1
        current = node_id
        visited: set[str] = set()
        while current in parent_by_child:
            if current in visited:
                break
            visited.add(current)
            current = parent_by_child[current]
            depth += 1
            if depth > 64:
                break
        return depth

    def _bounded_text(self, text: str | None) -> str | None:
        if text is None:
            return None
        if len(text) <= self.settings.max_text_length:
            return text
        return text[: self.settings.max_text_length]

    def _descendants(self, index: DomSnapshotIndex, node: SnapshotNode) -> list[SnapshotNode]:
        nodes_by_index = {node.index: node for node in index.nodes}
        result: list[SnapshotNode] = []
        pending = list(node.children)
        while pending:
            child_index = pending.pop(0)
            child = nodes_by_index.get(child_index)
            if child is None:
                continue
            result.append(child)
            pending.extend(child.children)
        return result
