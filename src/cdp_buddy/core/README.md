# Core capability contracts

This module is the bottom-up implementation shared by the future MCP server
and the existing panel. It intentionally has no MCP transport dependency.

## Multi-tab management

`TabManager` uses one browser-level WebSocket connection with Target domain
flat sessions.

Public operations:

- `list_tabs()` returns `TabSummary` objects: `target_id`, `type`, `title`,
  `url`, `attached`, and optional `session_id`.
- `create_tab(url)` returns `TabCommandResult` with `target_id`.
- `activate_tab(target_id)` and `close_tab(target_id)` return
  `TabCommandResult`.
- `attach_tab(target_id)` returns `TabCommandResult` with `session_id`.
- `send_to_tab(session_id, method, params)` is an internal seam for upper
  layers; upper layers must wrap it with their own semantic whitelist.
- `on_event(listener)` emits `TabEvent` containing `target_id`, `session_id`,
  `method`, and `params`.

## Generic page composition

`PageDriver` wraps generic Page/Runtime commands for one attached tab. It does
not encode product flows or UI assertions.

Public operations:

- `navigate(session_id, url, timeout=...)` enables the Page domain, navigates,
  and polls `document.readyState === 'complete'`.
- `evaluate(session_id, expression, ...)` evaluates JavaScript with explicit
  await/return-by-value controls and raises on exception details.
- `wait_for_expression(session_id, expression, timeout=...)` polls a truthy
  JavaScript predicate.
- `screenshot(session_id, ...)` returns decoded screenshot bytes.

The registry consumes `Target.attachedToTarget`, `Target.detachedFromTarget`,
`Target.targetCreated`, `Target.targetInfoChanged`, and
`Target.targetDestroyed`. Other session-scoped events are attributed to a tab
only when the session is currently attached and known.

## Cookie management

`CookieManager` uses `Storage.getCookies` and `Storage.setCookies`; deletion is
implemented through `Network.deleteCookies`.

Public contract:

- `list_cookies(...)` returns `CookieMetadata` by default. Values are returned
  only as `CookieRecord` when the caller explicitly passes
  `include_values=True`.
- `set_cookies(cookies, ...)` validates names, required fields, and supported
  fields before sending the command.
- `delete_cookies(...)` requires both `confirm=True` and a non-empty exact
  domain scope. Optional `names` narrows deletion.
- Partitioned cookies are rejected unless explicitly enabled through settings.

The default upper-layer tool should expose metadata only. Value disclosure,
setting, and deletion are separate explicit operations with documented side
effects.

## DOM snapshot querying

`DomQueryEngine` accepts `DOMSnapshot.captureSnapshot` output and never parses
raw HTML. Chrome remains the single DOM source of truth.

Public contract:

- `capture_params(...)` builds the semantic capture parameters.
- `resolve_snapshot(snapshot)` returns internal indexes for all documents.
- `query(indexes, ...)` returns `DomQueryResult` per document with
  `document_url`, `title`, bounded `nodes`, and `total_matches`.
- `DomQueryNode.to_public_dict()` exposes camelCase fields for JSON-facing
  consumers: `nodeIndex`, `nodeType`, `nodeName`, `text`, `attributes`,
  `backendNodeId`, `clickable`, `children`, and `frameId`.
- Query filters are intentionally simple: `tag`, one attribute name/value,
  text substring, clickable-only, and document URL. More expressive selectors
  should be added only after the upper-layer tool contract is defined.

## Verification boundary

All current tests use deterministic fake CDP clients. They verify routing,
contracts, validation, and bounded output, not real Chrome behavior.
