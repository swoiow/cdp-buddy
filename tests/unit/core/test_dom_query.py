"""Tests for DOMSnapshot query engine."""

from __future__ import annotations

import pytest

from cdp_buddy.core.contracts import DomForm, DomLink
from cdp_buddy.core.dom_query import DomQueryEngine, DomQueryError, DomQuerySettings


SNAPSHOT: dict = {
    "documents": [
        {
            "documentURL": 0,
            "title": 1,
            "frameId": 2,
            "layout": {"nodeIndex": [4], "text": [8]},
            "nodes": {
                "parentIndex": [-1, 0, 0, 1, 0],
                "nodeType": [9, 1, 1, 3, 1],
                "nodeName": [3, 4, 5, 6, 5],
                "nodeValue": [-1, -1, -1, 7, -1],
                "backendNodeId": [1, 2, 3, 4, 5],
                "attributes": [[], [9, 10, 11, 12], [], [], [13, 14]],
                "isClickable": {"index": [4]},
            },
        },
    ],
    "strings": [
        "https://example.test/",
        "Example",
        "frame-1",
        "#document",
        "A",
        "BUTTON",
        "#text",
        "Home",
        "Click",
        "href",
        "https://example.test/home",
        "class",
        "link",
        "type",
        "button",
    ],
}

FORM_SNAPSHOT: dict = {
    "documents": [
        {
            "documentURL": 0,
            "title": 1,
            "frameId": 2,
            "layout": {},
            "nodes": {
                "parentIndex": [-1, 0, 1, 1],
                "nodeType": [9, 1, 3, 1],
                "nodeName": [3, 4, 5, 7],
                "nodeValue": [-1, -1, 6, -1],
                "backendNodeId": [1, 2, 3, 4],
                "attributes": [[], [8, 9, 10, 11], [], [12, 13, 14, 15, 16, 17]],
                "isClickable": {"index": []},
            },
        },
    ],
    "strings": [
        "https://example.test/login",
        "Login",
        "frame-1",
        "#document",
        "FORM",
        "#text",
        "Email",
        "INPUT",
        "action",
        "/login",
        "method",
        "post",
        "name",
        "email",
        "type",
        "text",
        "required",
        "",
    ],
}


def test_engine_resolves_snapshot_and_queries_semantic_nodes() -> None:
    engine = DomQueryEngine()
    indexes = engine.resolve_snapshot(SNAPSHOT)
    assert indexes[0].document_url == "https://example.test/"
    assert indexes[0].title == "Example"

    results = engine.query(indexes, tag="button", clickable_only=True)
    assert results[0].total_matches == 1
    node = results[0].nodes[0]
    assert node.node_name == "BUTTON"
    assert node.attributes == {"type": "button"}
    assert node.text == "Click"
    assert node.clickable is True
    assert node.backend_node_id == 5


def test_engine_queries_attributes_and_text() -> None:
    engine = DomQueryEngine()
    indexes = engine.resolve_snapshot(SNAPSHOT)

    by_attribute = engine.query(indexes, attribute_name="href")
    assert by_attribute[0].total_matches == 1

    by_text = engine.query(indexes, text_contains="home")
    assert by_text[0].total_matches == 1

    no_match = engine.query(indexes, tag="button", attribute_name="type", attribute_value="submit")
    assert no_match[0].total_matches == 0


def test_engine_filters_documents_and_bounds_results() -> None:
    engine = DomQueryEngine(DomQuerySettings(max_result_nodes=1))
    indexes = engine.resolve_snapshot(SNAPSHOT)
    results = engine.query(indexes, document_url="https://other.test/")
    assert results == []

    bounded = engine.query(indexes)
    assert bounded[0].total_matches == 3
    assert len(bounded[0].nodes) == 1


def test_engine_rejects_malformed_snapshots_and_queries() -> None:
    engine = DomQueryEngine()
    with pytest.raises(DomQueryError):
        engine.resolve_snapshot({"documents": [], "strings": "not-a-list"})

    with pytest.raises(DomQueryError):
        engine.resolve_snapshot({"documents": [{}], "strings": "not-a-list"})

    with pytest.raises(DomQueryError):
        engine.query([], tag="not a tag")


def test_capture_params_request_dom_rects_by_default() -> None:
    engine = DomQueryEngine()
    params = engine.capture_params()
    assert params["includeDOMRects"] is True
    assert params["computedStyles"] == []


def test_engine_resolves_flat_attribute_rows_by_node_index() -> None:
    engine = DomQueryEngine()
    snapshot = {
        "documents": [
            {
                "documentURL": 0,
                "title": 1,
                "nodes": {
                    "parentIndex": [-1, 0],
                    "nodeType": [9, 1],
                    "nodeName": [2, 2],
                    "backendNodeId": [9, 10],
                    "attributes": [[], [3, 4]],
                    "nodeValue": [-1, -1],
                    "isClickable": {"index": []},
                },
                "layout": {},
            }
        ],
        "strings": ["https://example.test", "Example", "main", "id", "tab-a"],
    }

    indexes = engine.resolve_snapshot(snapshot)
    result = engine.query(indexes, tag="main")

    assert result[0].nodes[0].attributes["id"] == "tab-a"


def test_engine_extracts_links_with_filters_and_bounds() -> None:
    engine = DomQueryEngine(DomQuerySettings(max_semantic_items=1))
    indexes = engine.resolve_snapshot(SNAPSHOT)

    result = engine.list_links(indexes, contains="home")

    assert result.total_matches == 1
    assert result.document_urls == ("https://example.test/",)
    link = result.items[0]
    assert isinstance(link, DomLink)
    assert link.node_index == 1
    assert link.href == "https://example.test/home"
    assert link.text == "Home"
    assert link.document_url == "https://example.test/"

    bounded = engine.list_links(indexes)
    assert bounded.total_matches == 1


def test_engine_extracts_forms_and_fields() -> None:
    engine = DomQueryEngine()
    indexes = engine.resolve_snapshot(FORM_SNAPSHOT)

    result = engine.list_forms(indexes)

    assert result.total_matches == 1
    assert result.document_urls == ("https://example.test/login",)
    form = result.items[0]
    assert isinstance(form, DomForm)
    assert form.node_index == 1
    assert form.action == "/login"
    assert form.method == "post"
    assert form.document_url == "https://example.test/login"
    field = form.fields[0]
    assert field.node_index == 3
    assert field.name == "email"
    assert field.field_type == "text"
    assert field.required is True
    assert field.label is None


def test_engine_returns_bounded_text_summary() -> None:
    engine = DomQueryEngine(DomQuerySettings(max_text_length=10))
    indexes = engine.resolve_snapshot(FORM_SNAPSHOT)

    summaries = engine.list_text_summary(indexes, document_url="https://example.test/login")

    assert len(summaries) == 1
    assert summaries[0].document_url == "https://example.test/login"
    assert summaries[0].title == "Login"
    assert summaries[0].text == "Email"
    assert summaries[0].total_text_length == 5

    bounded = engine.list_text_summary(indexes, max_length=4)
    assert bounded[0].text == "Emai"
    assert bounded[0].total_text_length == 5


def test_engine_extracts_bounded_accessibility_tree() -> None:
    engine = DomQueryEngine()
    snapshot = {
        "nodes": [
            {
                "nodeId": "root",
                "role": {"value": "RootWebArea"},
                "name": {"value": "Example"},
                "childIds": ["button"],
            },
            {
                "nodeId": "button",
                "role": {"value": "button"},
                "name": {"value": "Submit"},
                "properties": [
                    {"name": "focusable", "value": {"value": True}},
                    {"name": "clickable", "value": {"value": True}},
                ],
                "childIds": ["deep"],
            },
            {
                "nodeId": "deep",
                "role": {"value": "staticText"},
                "name": {"value": "Deep text"},
            },
        ]
    }

    result = engine.extract_accessibility_tree(
        snapshot,
        document_url="https://example.test",
        max_depth=2,
    )

    assert result.document_url == "https://example.test"
    assert result.total_nodes == 3
    assert [node.node_id for node in result.nodes] == ["root", "button"]
    assert result.nodes[0].children == ("button",)
    assert result.nodes[1].role == "button"
    assert result.nodes[1].name == "Submit"
    assert result.nodes[1].clickable is True
    assert result.nodes[1].focusable is True

    with pytest.raises(DomQueryError):
        engine.extract_accessibility_tree(
            snapshot,
            document_url="https://example.test",
            max_depth=0,
        )
    with pytest.raises(DomQueryError):
        engine.extract_accessibility_tree(
            {"nodes": "bad"},
            document_url="https://example.test",
        )


@pytest.mark.asyncio
async def test_dom_text_uses_text_limit_not_node_limit() -> None:
    engine = DomQueryEngine(DomQuerySettings(max_result_nodes=5, max_text_length=8))
    assert engine._bounded_text("1234567890") == "12345678"
