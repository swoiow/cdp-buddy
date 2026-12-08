"""Query engine for CDP DOMSnapshot results.

The engine keeps Chrome as the single source of DOM truth. It accepts
DOMSnapshot.captureSnapshot output, resolves its string table and node indexes,
and returns bounded semantic query results. It never parses raw HTML.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cdp_buddy.core.contracts import DomQueryNode, DomQueryResult


class DomQueryError(ValueError):
    """Raised when a snapshot or query is malformed."""


@dataclass(frozen=True, slots=True)
class DomQuerySettings:
    """Limits for snapshot queries."""

    max_result_nodes: int = 100
    max_text_length: int = 500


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

    def _resolve_document(
        self, document: Mapping[str, Any], strings: Sequence[Any]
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

        def resolve_string(index: Any) -> str:
            if index is None:
                return ""
            if isinstance(index, int):
                if index < 0:
                    return ""
                if index < 0 or index >= len(strings):
                    raise DomQueryError("snapshot string index is out of range")
                return str(strings[index])
            if isinstance(index, list):
                return "".join(resolve_string(item) for item in index)
            return str(index)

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
        self, attributes: Sequence[Any], resolve_string: Any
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

    def _bounded_text(self, text: str | None) -> str | None:
        if text is None:
            return None
        if len(text) <= self.settings.max_text_length:
            return text
        return text[: self.settings.max_text_length]
