# Test policy

## Layers and run commands

The owner of a test is the contract it verifies, not the name of the production file or the number of classes touched.

| Layer | Scope | Dependency boundary | Command |
| --- | --- | --- | --- |
| Unit | Core rules, command building, DTOs, stores, error contracts | In-process; fake CDP at the I/O boundary; no live browser or network | `python -m pytest tests/unit -q` |
| Integration | MCP registration/schema/serialization, real managers, stdio with local fake CDP, CLI and smoke harness, optional Panel ASGI | Real adapters; local deterministic transport; no external browser | `python -m pytest tests/integration -q -ra` |
| E2E | Real Obscura engine + actual MCP stdio + local web page | Real engine and wire protocol, isolated profile and localhost fixture | `python -m pytest tests/e2e -q -ra` |

Install the project with the `test` extra; install `test,panel` when explicitly validating Panel ASGI. Without Bee ASGI, those integration modules skip with a reason (their unit-level store/DTO tests still run). An E2E run is only accepted when a real-engine test runs: set `CDP_BUDDY_OBSCURA_BIN` to the executable; a skip is not E2E success. The default `python -m pytest -q -ra` discovers all three trees. The direct core Chrome smoke is deliberately a separate manual live check, not a second implementation of the E2E MCP tests:

```sh
python scripts/mcp_live_smoke.py --chrome /path/to/chrome --chrome-port 9333 --json-report smoke.json
```

Use a dedicated isolated browser for `--connect-only` (not a personal profile); the script reads cookie metadata, never values, and closes only the tabs it creates. A managed launch uses a unique temporary profile. Automated smoke contract tests exercise the orchestration without launching Chrome.

## How to write a test

1. **Contract first.** Describe the observable invariant and owner before selecting a layer. Use Arrange / Act / Assert. Name tests by scenario and expected outcome. One behavioral reason to fail per test; use parametrization when only input varies.
2. **Test behavior, not implementation trivia.** Assert status, public fields, side effects and forbidden side effects. Exact structures matter only when the whole structure is the published contract. For JSON Schema check type/default/required and meaningful restrictions; do not assert incidental SDK titles or presentation details.
3. **Use real business rules once.** Fake the external boundary (CDP response, transport, process), never reimplement filtering, verification, normalization or routing in a fake. Shared fakes live in `tests/support`; test modules do not import each other. Prefer a small scenario-specific double to a generic simulated browser.
4. **Coverage by risks.** At the lowest reliable layer cover normal, boundary, invalid and failure cases. Only add integration cases for ownership/wiring, serialization, error translation or lifecycle. Add E2E when browser behavior or transport reality is essential, not for every combination already covered at unit level.
5. **Deterministic and isolated.** Use ephemeral ports, per-test fixtures, local HTML, timeouts, and `finally` cleanup. No user browser, actual account, fixed shared port, sleeps as correctness assertions, or persistent temporary server. For concurrency validate outcomes (e.g. a single flat attach), not scheduler timing.
6. **Regression discipline.** Reproduce the defect with a focused failing test when possible. Distinguish production bugs from brittle assertions and missing optional dependencies; repair the actual owner. Never weaken a real invariant just to pass. Run the affected layer, then the default suite; report real E2E and skipped cases separately.

Example: `unit/core/test_cookies.py` owns domain matching, redaction, scope and mutation validation. `integration/test_mcp_cookies.py` checks the real manager through registered tools: actual metadata/opt-in payload, parameter forwarding, refusal without confirmation, and page-session route. It uses the same fake CDP transport, not a second CookieManager. `integration/test_live_smoke_contract.py` verifies the live harness report, attribution and cleanup; the E2E form case checks actual page input and submission behavior.
