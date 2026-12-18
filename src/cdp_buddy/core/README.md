"""Core layer guide and contract index."""

## Modules

- `tabs.py`: browser-level Target registry, flat sessions, and event attribution.
- `observe.py`: semantic observation sessions and bounded event projections.
- `page.py`: reusable Page/Runtime command composition.
- `cookies.py`: cookie mutation with metadata-first contracts.
- `dom_query.py`: DOMSnapshot parsing and bounded semantic queries.
- `chrome_discovery.py`: read-only local Chrome executable and profile-path discovery.
- `contracts.py`: all public DTOs shared by core and MCP.

## Chrome discovery contract

- `ChromeCandidate`: executable path, discovery source (`fixed-location` or `path`), and existence/execute permission flag.
- `ChromeDiscoveryResult`: platform, bounded candidates, first executable path, and an advisory profile directory.
- Discovery never starts Chrome or creates directories. The suggested profile is `~/.cdp-buddy-profile`; if the home directory is not writable, the core returns `null` and a future explicit launch tool may fall back to `.cdp-buddy-profile` under the current project.

## Observation contract

- `ObservationSession`: `target_id`, `session_id`, semantic `domains`, `created_at`.
- `ObservationCommandResult`: `target_id`, newly changed `domains`, `action`, `success`.
- `NetworkRequestSummary`: request-level projection with `request_id`, `target_id`, sequence bounds, URL, method, status, resource type, size, and terminal flags.
- `NetworkRequestPage`: bounded requests, `total_matching`, and `next_since_seq`.

The observation center is initialized when the browser session connects. It is
not a generic async task hub and does not issue persistent task ids. Observation
state is process-local and bounded.

## DOM semantic contract

- `DomSearchNode`: result index, tag/id/class, bounded text, href, input type/value/name.
- `DomSearchResult`: selector, engine (`css` or `xpath`), bounded nodes, total match count, optional staged error.
- `DomSearchError`: failure stage (`execute-search`, `evaluate-expression`, `parse-response`), message, exception type, optional CDP code/data.
- `DomLink`: node index, href, bounded text, clickable flag, target/rel, document URL.
- `DomForm`: node index, action, method, form controls, document URL.
- `DomFormField`: node index, name, type, value, required/disabled flags, node text.
- `DomSemanticResult`: bounded items, total match count, and document URLs.
- `DomTextSummary`: document URL, title, bounded text, and total source text length.
- `AccessibilityNode`: node id, role, name/value/description, interaction flags, child ids.
- `AccessibilityTreeResult`: document URL, bounded nodes, and total source node count.

Semantic extraction always operates on a newly resolved `DOMSnapshot.captureSnapshot`
result. The default item limit is 100 and text is bounded by `max_text_length`.
`extract_text_summary` intentionally means bounded text collection, not article
extraction. `capture_accessibility_tree` uses `Accessibility.getFullAXTree` as a
separate semantic view, defaults to at most 200 nodes, and requires a positive
`max_depth`. No label inference is performed from sibling or parent nodes; a field
label is the node's own text or null.

Selector search executes directly in the live page through
`document.querySelectorAll` or `document.evaluate`. It never builds a second
DOM representation; failed searches return a `DomSearchError` DTO instead of
raising, so callers can inspect the failing stage.

## Page composition contract

- `ScriptEvaluationResult`: by-value evaluation result and optional bounded error.
- `ScriptExceptionSummary`: message, exception type, line/column/URL, and at most 10 stack frames.
- `ScriptStackFrame`: function name, URL, line, and column.
- `SelectorWaitResult`: found flag, selector, engine, match count, timed-out flag, and optional staged error.
- `PageDriver.evaluate` keeps the legacy throwing behavior; `evaluate_script` is the structured API.
- Waits use a 0.01-60 second timeout, a default 0.1 second poll interval, and a per-call interval override. The interval is at least 0.01 seconds and never greater than the timeout.
- Screenshots accept only `jpeg`, `png`, or `webp`, validate base64 strictly, and reject decoded payloads over 5 MiB.

## Network projection limits

- Requests are keyed by `(target_id, requestId)`, not requestId alone.
- Default retention is 500 request summaries; default page size is 100.
- Raw headers, cookies, and post data are never exposed by this layer.
