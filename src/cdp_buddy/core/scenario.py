"""High-level scenario composition: fewer round trips, fewer tokens.

Atomic tools force an agent into observe-act-observe loops where every
observation re-pays full page state. This layer composes the atomic
drivers into scenario operations that return one bounded digest:

- ``page_digest``: one call = url/title/text/links/forms/actionable
  elements with ready-to-use selectors (replaces 4-6 atomic calls).
- ``run_steps``: a validated action sequence executed server-side,
  one compact result per step plus an optional final digest.
- ``fill_form``: many fields (+ optional submit/wait) in one call.
- ``click_and_wait``: click, wait for the consequence, return digest.
"""

from __future__ import annotations

from typing import Any

from cells import json

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.contracts import (
    DigestDiff,
    ExtractListResult,
    FillFormResult,
    PageDigest,
    RunStepsResult,
    StepResult,
)
from cdp_buddy.core.input import InputDriver
from cdp_buddy.core.observe import ObservationCenter
from cdp_buddy.core.page import PageDriver
from cdp_buddy.core.tabs import TabManager
from cdp_buddy.tracing import traced


class ScenarioError(CDPError):
    """Raised when a scenario request is malformed."""


_DIGEST_EXPRESSION = """(() => {
  const selectorFor = (node) => {
    if (node.id) return '#' + CSS.escape(node.id);
    const parts = [];
    let current = node;
    while (current && current.nodeType === 1 && parts.length < 4) {
      let part = current.tagName.toLowerCase();
      const parent = current.parentElement;
      if (parent) {
        const same = [...parent.children].filter(c => c.tagName === current.tagName);
        if (same.length > 1) part += ':nth-of-type(' + (same.indexOf(current) + 1) + ')';
      }
      parts.unshift(part);
      current = parent;
    }
    return parts.join(' > ');
  };
  const visible = (node) => {
    const rect = node.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const text = (node) => (node.innerText || node.textContent || '').trim().slice(0, 120);
  const links = [...document.querySelectorAll('a[href]')]
    .filter(visible)
    .slice(0, __MAX_LINKS__)
    .map(a => ({text: text(a), href: a.href}));
  const forms = [...document.querySelectorAll('form')].slice(0, 5).map(form => ({
    action: form.action || null,
    method: (form.method || 'get').toLowerCase(),
    fields: [...form.querySelectorAll('input, textarea, select')].slice(0, 20).map(f => ({
      selector: selectorFor(f),
      name: f.name || null,
      type: (f.type || f.tagName).toLowerCase(),
      required: !!f.required,
    })),
  }));
  const actionable = [...document.querySelectorAll(
    'button, input[type=submit], input[type=button], [role=button]')]
    .filter(visible)
    .slice(0, __MAX_ACTIONABLE__)
    .map(node => ({text: text(node) || node.value || '', selector: selectorFor(node)}));
  return {
    url: location.href,
    title: document.title,
    readyState: document.readyState,
    text: (document.body ? document.body.innerText : '').trim().slice(0, __MAX_TEXT__),
    links, forms, actionable,
    frames: [...document.querySelectorAll('iframe')].slice(0, 10).map(f => ({
      src: f.src || null, name: f.name || null,
      title: f.title || null })),
  };
})()"""

_STEP_ACTIONS = frozenset(
    {
        "navigate",
        "click",
        "type",
        "press",
        "scroll",
        "wait_selector",
        "wait_expression",
        "wait_network_idle",
    }
)
_STEP_FIELDS = frozenset(
    {
        "action",
        "url",
        "selector",
        "query_type",
        "text",
        "key",
        "modifiers",
        "delta_x",
        "delta_y",
        "timeout",
        "expression",
    }
)


class ScenarioDriver:
    """Compose page/input drivers into token-bounded scenario operations."""

    def __init__(
        self,
        tabs: TabManager,
        page: PageDriver,
        input_driver: InputDriver,
        observe: ObservationCenter | None = None,
    ) -> None:
        self.tabs = tabs
        self.page = page
        self.input = input_driver
        self.observe = observe
        self.max_steps = 50

    @traced
    async def page_digest(
        self,
        session_id: str,
        *,
        max_text: int = 2000,
        max_links: int = 30,
        max_actionable: int = 30,
        observe: bool = True,
    ) -> PageDigest:
        """One bounded observation of a page: state + actionable surface."""
        if not 0 <= max_text <= 20_000:
            raise ScenarioError("max_text must be between 0 and 20000")
        if not 0 <= max_links <= 200 or not 0 <= max_actionable <= 200:
            raise ScenarioError("max_links/max_actionable must be between 0 and 200")
        expression = (
            _DIGEST_EXPRESSION.replace("__MAX_TEXT__", str(max_text))
            .replace("__MAX_LINKS__", str(max_links))
            .replace("__MAX_ACTIONABLE__", str(max_actionable))
        )
        value = await self.page.evaluate(session_id, expression, await_promise=False)
        if not isinstance(value, dict):
            raise ScenarioError("page digest evaluation returned malformed result")
        issues: tuple = ()
        failed: tuple = ()
        if self.observe is not None:
            target_id = next((t for t, s in self.tabs.sessions.items() if s == session_id), None)
            if target_id is not None:
                if observe:
                    # Scenario layer owns this convenience: enabling the
                    # semantic domains here saves the agent an observe_tab
                    # round trip before every first digest.
                    missing = [
                        domain
                        for domain in ("network", "runtime", "log")
                        if not self.observe.is_observing(target_id, domain)
                    ]
                    if missing:
                        await self.observe.observe_tab(target_id, missing)
                issues = self.observe.list_console_issues(target_id)
                failed = self.observe.failed_requests(target_id)
        return PageDigest(
            url=str(value.get("url", "")),
            title=str(value.get("title", "")),
            ready_state=str(value.get("readyState", "")),
            text=str(value.get("text", "")),
            links=tuple(value.get("links") or ()),
            forms=tuple(value.get("forms") or ()),
            actionable=tuple(value.get("actionable") or ()),
            frames=tuple(value.get("frames") or ()),
            issues=issues,
            failed_requests=failed,
        )

    @traced
    async def run_steps(
        self,
        session_id: str,
        steps: list[dict[str, Any]],
        *,
        stop_on_error: bool = True,
        digest_mode: str = "full",
    ) -> RunStepsResult:
        """Execute a validated action sequence server-side in one call."""
        if not steps:
            raise ScenarioError("at least one step is required")
        if len(steps) > self.max_steps:
            raise ScenarioError(f"at most {self.max_steps} steps per call")
        if digest_mode not in {"full", "diff", "none"}:
            raise ScenarioError("digest_mode must be 'full', 'diff', or 'none'")
        before = (
            await self.page_digest(session_id, max_text=1000) if digest_mode == "diff" else None
        )
        results: list[StepResult] = []
        for index, step in enumerate(steps):
            action = self._validate_step(step)
            try:
                detail = await self._run_step(session_id, action, step)
                results.append(StepResult(index=index, action=action, success=True, detail=detail))
            except CDPError as exc:
                results.append(
                    StepResult(index=index, action=action, success=False, detail=str(exc))
                )
                if stop_on_error:
                    break
        digest = None
        diff = None
        if digest_mode != "none" and (not results or results[-1].success or not stop_on_error):
            after = await self.page_digest(session_id, max_text=1000)
            if digest_mode == "diff" and before is not None:
                diff = _diff_digest(before, after)
            else:
                digest = after
        return RunStepsResult(steps=tuple(results), digest=digest, diff=diff)

    @traced
    async def fill_form(
        self,
        session_id: str,
        fields: list[dict[str, Any]],
        *,
        submit_selector: str | None = None,
        wait_selector: str | None = None,
        timeout: float = 15.0,
        verify: bool = True,
    ) -> FillFormResult:
        """Replace form values, verify together before optional submission."""
        if not fields:
            raise ScenarioError("at least one field is required")
        if len(fields) > 50:
            raise ScenarioError("at most 50 fields per call")
        if not isinstance(verify, bool):
            raise ScenarioError("verify must be a boolean")
        parsed: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        # Validate the full request before modifying any controls.
        for field in fields:
            if not isinstance(field, dict):
                raise ScenarioError("each field must be an object")
            unknown = set(field) - {"selector", "value", "query_type"}
            if unknown:
                raise ScenarioError(f"unsupported field keys: {sorted(unknown)}")
            selector = field.get("selector")
            value = field.get("value")
            query_type = field.get("query_type", "css")
            if not isinstance(selector, str) or not selector:
                raise ScenarioError("each field requires a selector")
            if not isinstance(value, str):
                raise ScenarioError("each field requires a string value")
            if len(value) > self.input.max_text_length:
                raise ScenarioError(f"field value exceeds input limit: {selector}")
            if not isinstance(query_type, str) or query_type not in {"css", "xpath"}:
                raise ScenarioError("field query_type must be css or xpath")
            identity = (query_type, selector)
            if identity in seen:
                raise ScenarioError(f"duplicate field selector: {selector}")
            seen.add(identity)
            parsed.append((selector, value, query_type))

        for selector, value, query_type in parsed:
            await self._fill_field(session_id, selector, value, query_type)
        if verify:
            await self._verify_fields(session_id, parsed)

        submitted = False
        if submit_selector:
            await self.input.click(session_id, selector=submit_selector)
            submitted = True
        if wait_selector:
            waited = await self.page.wait_for_selector(session_id, wait_selector, timeout=timeout)
            if not waited.found:
                raise ScenarioError(f"wait_selector not found after fill: {wait_selector}")
        digest = await self.page_digest(session_id, max_text=1000)
        return FillFormResult(
            filled=tuple(selector for selector, _, _ in parsed),
            submitted=submitted,
            digest=digest,
            verified=verify,
        )

    @traced
    async def click_and_wait(
        self,
        session_id: str,
        *,
        selector: str,
        query_type: str = "css",
        wait_selector: str | None = None,
        wait_expression: str | None = None,
        timeout: float = 15.0,
    ) -> RunStepsResult:
        """Click, wait for the consequence, return one digest."""
        steps: list[dict[str, Any]] = [
            {"action": "click", "selector": selector, "query_type": query_type}
        ]
        if wait_selector:
            steps.append({"action": "wait_selector", "selector": wait_selector, "timeout": timeout})
        if wait_expression:
            steps.append(
                {"action": "wait_expression", "expression": wait_expression, "timeout": timeout}
            )
        return await self.run_steps(session_id, steps)

    @traced
    async def extract_list(
        self,
        session_id: str,
        *,
        selector: str,
        fields: dict[str, str] | None = None,
        max_items: int = 50,
        max_text: int = 300,
    ) -> ExtractListResult:
        """Extract repeated elements (rows/cards/items) as structured data.

        ``fields`` maps output names to sub-selectors evaluated inside each
        item; a sub-selector ending in ``@attr`` reads that attribute.
        Without fields each item is {text, href?}.
        """
        if not selector:
            raise ScenarioError("selector is required")
        if not 1 <= max_items <= 500:
            raise ScenarioError("max_items must be between 1 and 500")
        if fields and len(fields) > 20:
            raise ScenarioError("at most 20 fields per extract_list call")
        expression = (
            "(() => { const fields = " + json.dumps(fields or {}) + ";"
            " const items = [...document.querySelectorAll(" + json.dumps(selector) + ")]"
            f".slice(0, {max_items});"
            " return items.map(node => {"
            "   const item = {text: (node.innerText || node.textContent || '')"
            f"     .trim().slice(0, {max_text})}};"
            "   const anchor = node.matches('a[href]') ? node : node.querySelector('a[href]');"
            "   if (anchor) item.href = anchor.href;"
            "   for (const [name, sub] of Object.entries(fields)) {"
            "     const at = sub.lastIndexOf('@');"
            "     const sel = at >= 0 ? sub.slice(0, at) : sub;"
            "     const attr = at >= 0 ? sub.slice(at + 1) : null;"
            "     const found = sel ? node.querySelector(sel) : node;"
            "     item[name] = found"
            "       ? (attr ? found.getAttribute(attr)"
            f"              : (found.innerText || found.textContent || '').trim().slice(0, {max_text}))"
            "       : null;"
            "   }"
            "   return item;"
            " }); })()"
        )
        value = await self.page.evaluate(session_id, expression, await_promise=False)
        if not isinstance(value, list):
            raise ScenarioError("extract_list evaluation returned malformed result")
        return ExtractListResult(selector=selector, count=len(value), items=tuple(value))

    async def _wait_network_idle(
        self, session_id: str, *, timeout: float, quiet: float = 0.5
    ) -> None:
        """Wait until no in-flight requests for a quiet window."""
        import asyncio
        import time

        if self.observe is None:
            raise ScenarioError("network observation is not available")
        target_id = next((t for t, s in self.tabs.sessions.items() if s == session_id), None)
        if target_id is None:
            raise ScenarioError("session is not attached to a known target")
        if not self.observe.is_observing(target_id, "network"):
            await self.observe.observe_tab(target_id, ["network"])
        deadline = time.monotonic() + timeout
        idle_since: float | None = None
        while time.monotonic() < deadline:
            if self.observe.network_inflight(target_id) == 0:
                idle_since = idle_since or time.monotonic()
                if time.monotonic() - idle_since >= quiet:
                    return
            else:
                idle_since = None
            await asyncio.sleep(0.05)
        raise ScenarioError(f"network not idle within {timeout}s")

    @staticmethod
    def _field_lookup(selector: str, query_type: str) -> str:
        encoded = json.dumps(selector)
        if query_type == "css":
            return f"document.querySelector({encoded})"
        return (
            f"document.evaluate({encoded}, document, null, "
            "XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue"
        )

    async def _fill_field(
        self, session_id: str, selector: str, value: str, query_type: str
    ) -> None:
        lookup = self._field_lookup(selector, query_type)
        mode = await self.page.evaluate(
            session_id,
            f"""(() => {{
                const n = {lookup};
                if (!n) return 'missing';
                if (n.disabled || n.readOnly) return 'not-editable';
                if (n.tagName === 'TEXTAREA') return 'text';
                if (n.tagName === 'SELECT' && !n.multiple) return 'select';
                if (n.tagName !== 'INPUT') return 'unsupported';
                if (['text','search','url','tel','password'].includes(n.type)) return 'text';
                if (['email','number','date','datetime-local','month','week',
                     'time','color','range'].includes(n.type)) return 'scalar';
                return 'unsupported';
            }})()""",
            await_promise=False,
        )
        if mode not in ("text", "select", "scalar"):
            raise ScenarioError(f"cannot fill field {selector}: {mode}")
        if mode in ("select", "scalar"):
            # These controls expose a semantic value, not an editable selection.
            # Refuse invalid options rather than clearing a select inadvertently.
            encoded_value = json.dumps(value)
            applied = await self.page.evaluate(
                session_id,
                f"""(() => {{
                    const n = {lookup};
                    if (!n || n.disabled || n.readOnly) return false;
                    const v = {encoded_value};
                    if (n.tagName === 'SELECT' &&
                        (n.multiple || !Array.from(n.options).some(o => o.value === v))) return false;
                    n.value = v;
                    n.dispatchEvent(new Event('input', {{bubbles: true}}));
                    n.dispatchEvent(new Event('change', {{bubbles: true}}));
                    return true;
                }})()""",
                await_promise=False,
            )
            if applied is not True:
                raise ScenarioError(f"cannot set field value: {selector}")
            return

        await self.input.click(session_id, selector=selector, query_type=query_type)
        # Focus and select the precise field. Ctrl+A is not a portable editing
        # command (some CDP implementations acknowledge it without selecting).
        selected = await self.page.evaluate(
            session_id,
            f"""(() => {{
                const n = {lookup};
                if (!n || n.disabled || n.readOnly || document.activeElement !== n ||
                    typeof n.select !== 'function') return false;
                n.select();
                return n.selectionStart === 0 && n.selectionEnd === n.value.length;
            }})()""",
            await_promise=False,
        )
        if selected is not True:
            raise ScenarioError(f"cannot select field for replacement: {selector}")
        if value:
            await self.input.type_text(session_id, value)
        else:
            await self.input.press_key(session_id, "Backspace")

    async def _verify_fields(self, session_id: str, fields: list[tuple[str, str, str]]) -> None:
        # One browser-side read after all edits, before submit. The readback
        # contains only booleans, never the actual field values.
        checks = [
            "(() => { try { const n = "
            + self._field_lookup(selector, query_type)
            + "; return !!n && n.value === "
            + json.dumps(value)
            + "; } catch { return false; } })()"
            for selector, value, query_type in fields
        ]
        matches = await self.page.evaluate(
            session_id,
            "[" + ",".join(checks) + "]",
            await_promise=False,
        )
        if not isinstance(matches, list) or len(matches) != len(fields):
            raise ScenarioError("form verification returned an invalid result; not submitted")
        failed = [
            selector
            for (selector, _, _), match in zip(fields, matches, strict=True)
            if match is not True
        ]
        if failed:
            raise ScenarioError(f"form verification failed for selectors: {failed}; not submitted")

    def _validate_step(self, step: dict[str, Any]) -> str:
        if not isinstance(step, dict):
            raise ScenarioError("each step must be an object")
        unknown = set(step) - _STEP_FIELDS
        if unknown:
            raise ScenarioError(f"unsupported step keys: {sorted(unknown)}")
        action = step.get("action")
        if action not in _STEP_ACTIONS:
            raise ScenarioError(
                f"unsupported step action: {action!r}; allowed: {sorted(_STEP_ACTIONS)}"
            )
        return str(action)

    async def _run_step(self, session_id: str, action: str, step: dict[str, Any]) -> str | None:
        timeout = float(step.get("timeout", 15.0))
        if action == "navigate":
            result = await self.page.navigate(session_id, str(step.get("url", "")), timeout=timeout)
            return str(result.get("frameId", ""))
        if action == "click":
            clicked = await self.input.click(
                session_id,
                selector=step.get("selector"),
                query_type=str(step.get("query_type", "css")),
            )
            return f"{clicked.x},{clicked.y}"
        if action == "type":
            await self.input.type_text(
                session_id,
                str(step.get("text", "")),
                selector=step.get("selector"),
                query_type=str(step.get("query_type", "css")),
            )
            return None
        if action == "press":
            await self.input.press_key(
                session_id,
                str(step.get("key", "")),
                modifiers=int(step.get("modifiers", 0)),
            )
            return None
        if action == "scroll":
            await self.input.scroll(
                session_id,
                delta_x=float(step.get("delta_x", 0)),
                delta_y=float(step.get("delta_y", 600)),
                selector=step.get("selector"),
            )
            return None
        if action == "wait_selector":
            waited = await self.page.wait_for_selector(
                session_id,
                str(step.get("selector", "")),
                query_type=str(step.get("query_type", "css")),
                timeout=timeout,
            )
            if not waited.found:
                raise ScenarioError(f"selector not found within {timeout}s: {step.get('selector')}")
            return f"matches={waited.match_count}"
        if action == "wait_network_idle":
            await self._wait_network_idle(session_id, timeout=timeout)
            return None
        # wait_expression
        await self.page.wait_for_expression(
            session_id, str(step.get("expression", "")), timeout=timeout
        )
        return None


def _diff_digest(before: PageDigest, after: PageDigest) -> DigestDiff:
    """Changed-parts-only projection between two digests."""
    before_links = {str(link.get("href")) for link in before.links}
    after_links = {str(link.get("href")) for link in after.links}
    before_actions = {str(item.get("selector")) for item in before.actionable}
    after_actions = {str(item.get("selector")) for item in after.actionable}
    before_issues = {(issue.level, issue.text) for issue in before.issues}
    before_failed = {str(item.get("url")) for item in before.failed_requests}
    return DigestDiff(
        url=after.url if after.url != before.url else None,
        title=after.title if after.title != before.title else None,
        text=after.text[:500] if after.text != before.text else None,
        links_added=tuple(sorted(after_links - before_links)),
        links_removed=tuple(sorted(before_links - after_links)),
        actionable_added=tuple(sorted(after_actions - before_actions)),
        actionable_removed=tuple(sorted(before_actions - after_actions)),
        new_issues=tuple(
            issue for issue in after.issues if (issue.level, issue.text) not in before_issues
        ),
        new_failed_requests=tuple(
            item for item in after.failed_requests if str(item.get("url")) not in before_failed
        ),
    )
