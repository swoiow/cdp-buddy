"""Core layer guide and contract index."""

## Modules

- `tabs.py`: browser-level Target registry, flat sessions, and event attribution.
- `observe.py`: semantic observation sessions and bounded event projections.
- `page.py`: reusable Page/Runtime command composition.
- `cookies.py`: cookie mutation with metadata-first contracts.
- `dom_query.py`: DOMSnapshot parsing and bounded semantic queries.
- `contracts.py`: all public DTOs shared by core and MCP.

## Observation contract

- `ObservationSession`: `target_id`, `session_id`, semantic `domains`, `created_at`.
- `ObservationCommandResult`: `target_id`, newly changed `domains`, `action`, `success`.
- `NetworkRequestSummary`: request-level projection with `request_id`, `target_id`, sequence bounds, URL, method, status, resource type, size, and terminal flags.
- `NetworkRequestPage`: bounded requests, `total_matching`, and `next_since_seq`.

The observation center is initialized when the browser session connects. It is
not a generic async task hub and does not issue persistent task ids. Observation
state is process-local and bounded.

## Network projection limits

- Requests are keyed by `(target_id, requestId)`, not requestId alone.
- Default retention is 500 request summaries; default page size is 100.
- Raw headers, cookies, and post data are never exposed by this layer.
