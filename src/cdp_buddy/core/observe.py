"""Observation sessions over attributed tab events.

The observation center is deliberately not a generic async task hub. It gives
one semantic operation for a tab (start observing a capability), keeps bounded
in-memory state, and provides synchronous projections such as network request
aggregation. Raw CDP events are consumed once and converted to public DTOs.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.contracts import (
    ConsoleIssue,
    NetworkRequestPage,
    NetworkRequestSummary,
    ObservationCommandResult,
    ObservationSession,
    TabEvent,
)
from cdp_buddy.core.tabs import TabManager
from cdp_buddy.tracing import traced


class ObservationCenterError(CDPError):
    """Raised when observation state or inputs are invalid."""


_DOMAIN_COMMANDS: dict[str, tuple[str, str]] = {
    "network": ("Network.enable", "Network.disable"),
    "page": ("Page.enable", "Page.disable"),
    "runtime": ("Runtime.enable", "Runtime.disable"),
    "log": ("Log.enable", "Log.disable"),
}


class ObservationCenterSettings:
    """Bounded-memory settings for observations and network aggregation."""

    def __init__(
        self,
        *,
        max_requests_per_tab: int = 500,
        max_returned_requests: int = 100,
    ) -> None:
        if max_requests_per_tab < 1 or max_returned_requests < 1:
            raise ValueError("observation limits must be positive")
        self.max_requests_per_tab = max_requests_per_tab
        self.max_returned_requests = max_returned_requests


class _NetworkAggregator:
    """Aggregate Network.* lifecycle events by requestId, per target."""

    def __init__(self, max_requests: int, max_returned: int) -> None:
        self.max_requests = max_requests
        self.max_returned = max_returned
        self.requests: OrderedDict[tuple[str, str], NetworkRequestSummary] = OrderedDict()
        self.last_seq = 0

    def apply(self, event: TabEvent, seq: int) -> None:
        if not event.method.startswith("Network."):
            return
        request_id = self._request_id(event)
        if request_id is None:
            return
        key = (event.target_id, request_id)
        current = self.requests.get(key)
        if current is None:
            current = NetworkRequestSummary(
                request_id=request_id,
                target_id=event.target_id,
                first_seq=seq,
                last_seq=seq,
                url="",
                method="",
            )
            self.requests[key] = current
            if len(self.requests) > self.max_requests:
                self.requests.popitem(last=False)
        current = self._merge(current, event, seq)
        self.requests.move_to_end(key)
        self.requests[key] = current
        self.last_seq = max(self.last_seq, seq)

    @staticmethod
    def _request_id(event: TabEvent) -> str | None:
        request_id = event.params.get("requestId")
        return str(request_id) if request_id is not None else None

    @staticmethod
    def _merge(
        current: NetworkRequestSummary,
        event: TabEvent,
        seq: int,
    ) -> NetworkRequestSummary:
        summary = current
        params = event.params
        if event.method == "Network.requestWillBeSent":
            request = params.get("request", {})
            summary = replace(
                summary,
                url=str(request.get("url", "")) if not summary.url else summary.url,
                method=str(request.get("method", "")) if not summary.method else summary.method,
                resource_type=_optional_str(params.get("type")) or summary.resource_type,
            )
        elif event.method == "Network.responseReceived":
            response = params.get("response", {})
            summary = replace(
                summary,
                status=_optional_int(response.get("status")),
                resource_type=_optional_str(params.get("type")) or summary.resource_type,
                encoded_data_length=_optional_int(response.get("encodedDataLength"))
                or summary.encoded_data_length,
                decoded_data_length=_optional_int(response.get("decodedBodyLength"))
                or summary.decoded_data_length,
            )
        elif event.method == "Network.dataReceived":
            summary = replace(
                summary,
                encoded_data_length=(summary.encoded_data_length or 0)
                + (_optional_int(params.get("encodedDataLength")) or 0),
                decoded_data_length=(summary.decoded_data_length or 0)
                + (_optional_int(params.get("dataLength")) or 0),
            )
        elif event.method == "Network.loadingFinished":
            summary = replace(
                summary,
                encoded_data_length=_optional_int(params.get("encodedDataLength"))
                or summary.encoded_data_length,
            )
        elif event.method == "Network.loadingFailed":
            summary = replace(
                summary,
                failed=True,
                blocked=params.get("blockedReason") is not None,
                canceled=params.get("canceled") is True,
            )
        elif event.method == "Network.requestServedFromCache":
            summary = replace(summary, from_cache=True)
        return replace(summary, last_seq=seq)

    def query(
        self,
        *,
        target_id: str | None = None,
        since_seq: int = 0,
        url_contains: str | None = None,
        method: str | None = None,
        status: int | None = None,
        resource_type: str | None = None,
        limit: int | None = None,
    ) -> NetworkRequestPage:
        summaries = [
            item
            for item in self.requests.values()
            if (target_id is None or item.target_id == target_id) and item.last_seq > since_seq
        ]
        if url_contains:
            needle = url_contains.lower()
            summaries = [item for item in summaries if needle in item.url.lower()]
        if method:
            summaries = [item for item in summaries if item.method.upper() == method.upper()]
        if status is not None:
            summaries = [item for item in summaries if item.status == status]
        if resource_type:
            summaries = [
                item
                for item in summaries
                if (item.resource_type or "").lower() == resource_type.lower()
            ]
        total = len(summaries)
        bounded_limit = (
            self.max_returned if limit is None else min(max(limit, 0), self.max_returned)
        )
        returned = summaries[:bounded_limit]
        next_since = returned[-1].last_seq if returned else (since_seq or None)
        return NetworkRequestPage(
            requests=tuple(returned),
            total_matching=total,
            next_since_seq=next_since,
        )


def _optional_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_str(value: Any) -> str | None:
    return str(value) if value is not None else None


class ObservationCenter:
    """Own semantic observation state for tabs and event projections."""

    def __init__(
        self,
        tabs: TabManager,
        *,
        settings: ObservationCenterSettings | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.tabs = tabs
        self.settings = settings or ObservationCenterSettings()
        self.clock = clock
        self.sessions: dict[str, ObservationSession] = {}
        self._network = _NetworkAggregator(
            self.settings.max_requests_per_tab,
            self.settings.max_returned_requests,
        )
        self._next_seq = 1
        self._issues: dict[str, list[ConsoleIssue]] = {}
        tabs.on_event(self.record)

    @traced
    async def observe_tab(
        self,
        target_id: str,
        domains: Iterable[str],
    ) -> ObservationCommandResult:
        """Attach a tab if needed and enable the requested semantic domains."""
        normalized = self._normalize_domains(domains)
        if not normalized:
            raise ObservationCenterError("at least one observation domain is required")

        session = self.sessions.get(target_id)
        live_session_id = self.tabs.sessions.get(target_id)
        if live_session_id is None:
            attached = await self.tabs.attach_tab(target_id)
            live_session_id = attached.session_id
            if live_session_id is None:
                raise ObservationCenterError("attach did not return a session id")
        session_id = live_session_id
        # A replaced sessionId means the old enables died with the old
        # session; re-enable everything this observation owns.
        session_replaced = session is not None and session.session_id != session_id

        for domain in normalized:
            if session is not None and domain in session.domains and not session_replaced:
                continue
            enable_method, _ = _DOMAIN_COMMANDS[domain]
            await self.tabs.send_to_tab(session_id, enable_method, {})
        if session_replaced and session is not None:
            for domain in session.domains:
                if domain in normalized:
                    continue
                enable_method, _ = _DOMAIN_COMMANDS[domain]
                await self.tabs.send_to_tab(session_id, enable_method, {})

        new_domains = tuple(
            domain for domain in normalized if session is None or domain not in session.domains
        )
        self.sessions[target_id] = ObservationSession(
            target_id=target_id,
            session_id=session_id,
            domains=tuple(sorted({*session.domains, *normalized})) if session else normalized,
            created_at=session.created_at if session else self.clock(),
        )
        return ObservationCommandResult(
            target_id=target_id,
            domains=new_domains,
            action="started",
            success=True,
        )

    @traced
    async def stop_observing_tab(
        self,
        target_id: str,
        domains: Iterable[str] | None = None,
    ) -> ObservationCommandResult:
        """Disable domains enabled by this center; never detach implicitly."""
        session = self.sessions.get(target_id)
        if session is None:
            raise ObservationCenterError(f"target is not observed: {target_id}")
        normalized = self._normalize_domains(domains) if domains is not None else session.domains
        if not normalized:
            raise ObservationCenterError("at least one observation domain is required")
        unknown = set(normalized) - set(session.domains)
        if unknown:
            raise ObservationCenterError(
                "domains were not enabled by this observation: " + ", ".join(sorted(unknown))
            )

        live_session_id = self.tabs.sessions.get(target_id)
        disabled: list[str] = []
        for domain in normalized:
            if live_session_id is not None:
                _, disable_method = _DOMAIN_COMMANDS[domain]
                await self.tabs.send_to_tab(live_session_id, disable_method, {})
            # No live session: enables died with it; local cleanup is enough.
            disabled.append(domain)

        remaining = tuple(domain for domain in session.domains if domain not in normalized)
        if remaining:
            self.sessions[target_id] = ObservationSession(
                target_id=target_id,
                session_id=live_session_id or session.session_id,
                domains=remaining,
                created_at=session.created_at,
            )
        else:
            self.sessions.pop(target_id, None)
        return ObservationCommandResult(
            target_id=target_id,
            domains=tuple(disabled),
            action="stopped",
            success=True,
        )

    def record(self, event: TabEvent) -> None:
        """Record one attributed tab event into bounded projections."""
        seq = self._next_seq
        self._next_seq += 1
        self._network.apply(event, seq)
        issue = _console_issue(event)
        if issue is not None:
            bucket = self._issues.setdefault(event.target_id, [])
            bucket.append(issue)
            del bucket[:-100]

    def is_observing(self, target_id: str, domain: str) -> bool:
        session = self.sessions.get(target_id)
        return session is not None and domain in session.domains

    def network_inflight(self, target_id: str) -> int:
        """Requests started but not finished/failed/canceled."""
        if target_id not in self.sessions:
            return 0
        page = self._network.query(target_id=target_id, limit=500)
        return sum(
            1
            for request in page.requests
            if request.status is None and not request.failed and not request.canceled
        )

    def list_console_issues(
        self,
        target_id: str,
        *,
        limit: int = 20,
    ) -> tuple[ConsoleIssue, ...]:
        """Return recent console errors/warnings and exceptions for a tab."""
        return tuple(self._issues.get(target_id, [])[-max(0, limit) :])

    def failed_requests(
        self,
        target_id: str,
        *,
        limit: int = 20,
    ) -> tuple[dict[str, Any], ...]:
        """Return compact failed/4xx-5xx request projections for a tab."""
        if target_id not in self.sessions:
            return ()
        page = self._network.query(target_id=target_id, limit=100)
        failed = [
            {
                "url": request.url,
                "method": request.method,
                "status": request.status,
                "failed": request.failed,
            }
            for request in page.requests
            if request.failed or (request.status is not None and request.status >= 400)
        ]
        return tuple(failed[-max(0, limit) :])

    @traced
    def list_network_requests(
        self,
        target_id: str,
        *,
        since_seq: int = 0,
        url_contains: str | None = None,
        method: str | None = None,
        status: int | None = None,
        resource_type: str | None = None,
        limit: int | None = None,
    ) -> NetworkRequestPage:
        """Return one bounded, request-level network projection for a tab."""
        if target_id not in self.sessions:
            raise ObservationCenterError(f"target is not observed: {target_id}")
        return self._network.query(
            target_id=target_id,
            since_seq=since_seq,
            url_contains=url_contains,
            method=method,
            status=status,
            resource_type=resource_type,
            limit=limit,
        )

    def _normalize_domains(self, domains: Iterable[str]) -> tuple[str, ...]:
        if isinstance(domains, str):
            raise ObservationCenterError("domains must be a list, not a string")
        normalized = tuple(sorted({str(domain).lower() for domain in domains}))
        unknown = set(normalized) - set(_DOMAIN_COMMANDS)
        if unknown:
            raise ObservationCenterError(
                "unsupported observation domains: " + ", ".join(sorted(unknown))
            )
        return normalized

    async def stop(self) -> None:
        """Disable all observation domains; tab attachment remains untouched."""
        for target_id in list(self.sessions):
            try:
                await self.stop_observing_tab(target_id)
            except CDPError:
                self.sessions.pop(target_id, None)


def _console_issue(event: TabEvent) -> ConsoleIssue | None:
    """Project console/log/exception events to one bounded issue, if severe."""
    params = event.params or {}
    if event.method == "Runtime.consoleAPICalled":
        level = str(params.get("type", ""))
        if level not in {"error", "warning", "assert"}:
            return None
        parts = [
            str(arg.get("value", arg.get("description", "")))
            for arg in params.get("args", [])
            if isinstance(arg, dict)
        ]
        return ConsoleIssue(level=level, text=" ".join(parts)[:500], source="console")
    if event.method == "Runtime.exceptionThrown":
        details = params.get("exceptionDetails") or {}
        exception = details.get("exception") or {}
        text = str(exception.get("description") or details.get("text") or "exception")
        return ConsoleIssue(level="error", text=text[:500], source="exception")
    if event.method == "Log.entryAdded":
        entry = params.get("entry") or {}
        level = str(entry.get("level", ""))
        if level not in {"error", "warning"}:
            return None
        return ConsoleIssue(level=level, text=str(entry.get("text", ""))[:500], source="log")
    return None
