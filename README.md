# CDP Buddy

CDP Buddy is a local Chrome DevTools Protocol automation framework: **40 semantic MCP tools + an optional Vue 3 dev panel**. The MCP server is the core product; the panel is an optional developer aid.

- **AI / automation callers**: drive multi-tab browsers through the stdio MCP server — observe network and console, query the DOM, send trusted input, orchestrate scenarios, manage cookies. Usable right after a plain install; no panel required.
- **Developers**: after opting into the `[panel]` extra, inspect pages through a local web panel (Elements / Console / Network), or compose your own automation on top of `cdp_buddy` as a Python library.

Current version: `0.7.2` (single source of truth is `src/cdp_buddy/version.py`; releases only change that value. Hatchling derives the distribution version from it, and the Python API, CLI, MCP server, and panel all read the same value).

> Security premise: a Chrome debugging port is equivalent to full control of that browser instance. Do not expose it to LAN or public networks; every default in this project binds to `127.0.0.1`.

**Obscura download guide** (optional E2E engine, needed only for real-engine tests, not for daily use):

- Windows: download `obscura-x86_64-windows.zip` from the [Obscura Releases](https://github.com/h4ckf0r0day/obscura/releases) page, extract it, and keep the runtime DLLs in the same directory as `obscura` / `obscura-worker`. Linux / macOS: download the matching `x86_64` / `aarch64` tar.gz from the same Releases page.
- To fetch a Chromium build kernel manually, use the Playwright build mirror: `https://playwright.azureedge.net/builds/chromium/<revision>/<filename>.zip`. For fallback hosts, replace `playwright.azureedge.net` with `https://playwright-verizon.azureedge.net` or `https://playwright.dev`. Revision and filename mappings are in the Playwright [browsers.json](https://github.com/microsoft/playwright/blob/main/packages/playwright-core/browsers.json).

---

## Architecture

The MCP server and the panel share the same core, but their entry points and lifecycles are fully independent:

```text
MCP client ── stdio ── mcp/ ── core/ ── cdp/ ── Chrome (CDP WebSocket)
                                              ↑
app-fe/ (Vue 3) ── HTTP+WS ── panel/ [optional] ──┘
```

- `cdp/` only cares about protocol and WebSocket transport; it knows nothing about tabs, cookies, or DOM semantics;
- `core/` composes CDP domains into reusable capabilities (tabs / page / cookies / dom_query / observe / input / scenario / chrome_discovery); public APIs freeze their DTOs before implementation;
- `mcp/` wraps MCP tools only through core public methods and depends on no panel code whatsoever;
- `panel/` (optional) is a Bee ASGI service that relies on core for page observation and session management;
- The backend does not pass through arbitrary CDP commands (the single retained debug escape hatch is `send_tab_command`); it exposes semantic tools only;
- The framework does not own caller business flows. Choosing tabs, filling forms, asserting, and organizing test steps belong to the caller.

---

## Installation

```powershell
# MCP server only (core install)
python -m pip install .

# With the dev panel (adds the [panel] extra, which brings bee-asgi);
# development installs add [test] as well
python -m pip install -e ".[panel,test]"
```

Dependency boundary: `websockets>=14` is a core direct dependency (the outbound WebSocket client used to connect to Chrome targets; it cannot be dropped). `bee-asgi` lives only in the `[panel]` extra (inbound HTTP/WebSocket service for the panel itself); an MCP-only install never pulls it in.

---

## Features

### MCP server (core, 40 tools)

stdio transport, connects to `http://127.0.0.1:9222` by default, manages multiple tabs through browser-level Target flat sessions, and attributes events to targets by `sessionId`. `launch_chrome` binds to loopback by default; only an explicit `bind="all"` binds to `0.0.0.0`.

- **Service & browser lifecycle (6)**: `server_info`, `find_chrome`, `launch_chrome`, `stop_chrome`, `browser_status`, `connect_browser`;
- **Tab management (6)**: `list_tabs`, `create_tab`, `activate_tab`, `close_tab`, `attach_tab`, `list_tab_events` (bounded in-memory event log);
- **Observation & network (3)**: `observe_tab` / `stop_observing_tab` enable network / page / runtime / log observation on demand; `list_network_requests` aggregates the request lifecycle by requestId and returns summaries only;
- **DOM & semantic extraction (8)**: `query_dom`, `search_dom`, `list_links`, `list_forms`, `extract_text_summary`, `capture_accessibility_tree`, `extract_list`, `capture_pdf` — all built on bounded snapshots or designated domains, no unbounded extraction;
- **Page driving (5)**: `navigate_tab`, `evaluate_tab_script`, `wait_for_expression`, `wait_for_selector`, `capture_screenshot` (5 MiB cap after decoding);
- **Trusted input (4)**: `click_element`, `type_text`, `press_key`, `scroll_tab`, all trusted Input domain events;
- **Scenario orchestration (4)**: `page_digest`, `run_steps` (navigate / click / type / press / scroll / wait, with digest diff), `fill_form`, `click_and_wait`. `fill_form` uses replacement semantics: text fields are fully selected first, then typed into; empty values clear the field; selects and scalar inputs are set by value with events dispatched. It verifies all actual values together before the optional submit, and a failure blocks submission;
- **Cookie management (3)**: `list_cookies` (values redacted by default), `set_cookies` (field whitelist), `delete_cookies` (requires `confirm=true` plus a scoped domain);
- **Debug escape hatch (1)**: `send_tab_command`, no whitelist; business flows should not depend on it.

### Dev panel (optional, requires the `[panel]` extra)

Bee ASGI service on `127.0.0.1:8622` by default, serving bundled static assets; frontend development runs from `app-fe` (dev server on 8623, proxying `/api` to the backend). Panel capabilities:

- **Elements**: DOM tree, Overlay highlight, computed styles, selector / XPath search, attribute editing;
- **Console**: console / exception / log aggregation, expression evaluation, filtering, and history;
- **Network**: request lifecycle, filtering, headers and response body reading, WebSocket frames retained in the data contract.
