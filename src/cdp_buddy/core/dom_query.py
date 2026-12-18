"""Query engine for CDP DOMSnapshot results.

The engine keeps Chrome as the single source of DOM truth. It accepts
DOMSnapshot.captureSnapshot output, resolves its string table and node indexes,
and returns bounded semantic query results. It never parses raw HTML.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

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


class DomQueryError(ValueError):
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
        nodes_table = document.get("nodes", {})
        if not isinstance(nodes_table, Mapping):
            raise DomQueryError("snapshot document nodes is malformed")

        node_types = nodes_table.get("nodeType", [])
        node_names = nodes_table.get("nodeName", [])
        backend_node_ids = nodes_table.get("backendNodeId", [])
        clickable = nodes_table.get("isClickable", {}).get("index", [])
        attributes = nodes_table.get("attributes", [])
        text_values = nodes_table.get("nodeValue", [])
        children = nodes_table.get("children", [])
        layout = document.get("layout", {})
        layout_tree_nodes = layout.get("layoutTreeNodes", []) if isinstance(layout, dict) else []

        if not isinstance(node_types, list) or not isinstance(node_names, list):
            raise DomQueryError("snapshot node type/name data is malformed")
        if not isinstance(attributes, list) or not isinstance(children, list):
            raise DomQueryError("snapshot attribute/children data is malformed")
        if not isinstance(clickable, list):
            raise DomQueryError("snapshot clickable data is malformed")

        string_resolver = _SnapshotStringResolver(strings)
        resolve_string = string_resolver.resolve
        attribute_map = self._resolve_attributes(attributes, resolve_string)
        text_map = self._resolve_rare_strings(text_values, resolve_string)
        layout_text = {
            int(node["domNodeIndex"]): str(node["layoutText"])
            for node in layout_tree_nodes
            if isinstance(node, Mapping) and node.get("layoutText") is not None
        }

        nodes: list[SnapshotNode] = []
        child_rows = self._resolve_children(children)
        for position, node_type in enumerate(node_types):
            node_name = resolve_string(node_names[position]) if position < len(node_names) else ""
            nodes.append(
                SnapshotNode(
                    index=position,
                    node_type=int(node_type),
                    node_name=node_name,
                    text=text_map.get(position) or layout_text.get(position),
                    attributes=attribute_map.get(position, {}),
                    backend_node_id=(
                        int(backend_node_ids[position])
                        if position < len(backend_node_ids)
                        else None
                    ),
                    clickable=position in clickable,
                    children=child_rows.get(position, ()),
                    frame_id=None,
                )
            )

        document_url_index = document.get("documentURL")
        title_index = document.get("title")
        frame_id_index = document.get("frameId")
        return DomSnapshotIndex(
            document_url=resolve_string(document_url_index),
            title=resolve_string(title_index) or None,
            frame_id=resolve_string(frame_id_index) or None,
            nodes=nodes,
        )

    def _resolve_attributes(
        self,
        attributes: Sequence[Any],
        resolve_string: Any,
    ) -> dict[int, dict[str, str | None]]:
        resolved: dict[int, dict[str, str | None]] = {}
        for row in attributes:
            if isinstance(row, Sequence) and len(row) == 0:
                continue
            if isinstance(row, Sequence) and all(isinstance(item, int) for item in row):
                # Newer Chrome versions emit one [nameIndex, valueIndex, ...]
                # row per node. Row position is therefore the node index.
                if len(row) < 2 or len(row) % 2:
                    raise DomQueryError("snapshot attribute row is malformed")
                node_index = len(resolved)
                for offset in range(0, len(row), 2):
                    name = resolve_string(row[offset])
                    value = resolve_string(row[offset + 1])
                    resolved.setdefault(node_index, {})[name] = value
                continue
            if isinstance(row, Sequence) and len(row) == 3:
                # Newer Chrome versions flatten attributes as
                # [nodeIndex, [nameIndex, valueIndex, ...], shadowRootType].
                node_index = int(row[0])
                pairs = row[1]
            elif isinstance(row, Sequence) and len(row) == 2:
                node_index = int(row[0])
                pairs = row[1]
            else:
                raise DomQueryError("snapshot attribute row is malformed")
            if pairs is None:
                resolved.setdefault(node_index, {})
                continue
            if not isinstance(pairs, Sequence):
                raise DomQueryError("snapshot attribute pairs are malformed")
            values: dict[str, str | None] = {}
            for pair in pairs:
                if not isinstance(pair, Sequence) or len(pair) != 2:
                    raise DomQueryError("snapshot attribute pair is malformed")
                name = resolve_string(pair[0])
                value = resolve_string(pair[1]) if pair[1] is not None else None
                values[name] = value
            resolved.setdefault(node_index, {}).update(values)
        return resolved

    def _resolve_rare_strings(self, values: Any, resolve_string: Any) -> dict[int, str]:
        if not isinstance(values, Sequence):
            raise DomQueryError("snapshot rare string data is malformed")
        resolved: dict[int, str] = {}
        for row in values:
            if isinstance(row, int):
                # Newer Chrome versions encode rare strings directly in
                # nodeValue by string-table index. -1 means no value.
                if int(row) >= 0:
                    resolved[len(resolved)] = resolve_string(row)
                continue
            if not isinstance(row, Sequence) or len(row) != 2:
                raise DomQueryError("snapshot rare string row is malformed")
            resolved[int(row[0])] = resolve_string(row[1])
        return resolved

    def _resolve_children(self, children: Any) -> dict[int, tuple[int, ...]]:
        if not isinstance(children, Sequence):
            raise DomQueryError("snapshot children data is malformed")
        resolved: dict[int, tuple[int, ...]] = {}
        for row in children:
            if not isinstance(row, Sequence) or len(row) != 2:
                raise DomQueryError("snapshot children row is malformed")
            resolved[int(row[0])] = tuple(int(item) for item in row[1])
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

        bounded_nodes: list[AccessibilityNode] = []
        for node in nodes:
            if self._depth(node_id=node.node_id, by_id=by_id) > max_depth:
                continue
            children = tuple(
                child_id
                for child_id in node.children
                if self._depth(node_id=child_id, by_id=by_id) <= max_depth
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

    def _depth(self, *, node_id: str, by_id: dict[str, AccessibilityNode]) -> int:
        depth = 1
        current = node_id
        visited: set[str] = set()
        while current in by_id:
            current_child = current
            current = ""
            for candidate_id, candidate in by_id.items():
                if current_child in candidate.children:
                    current = candidate_id
                    break
            if not current or current in visited:
                break
            visited.add(current)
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
