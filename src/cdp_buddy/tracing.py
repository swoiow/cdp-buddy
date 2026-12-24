"""Function entry/exit tracing for development-time observability.

@AI: cdp-buddy is a development tool: when something misbehaves, the
fastest path to the cause is a log that shows which function was entered
with what, what it returned, and how long it took. ``@traced`` provides
exactly that on the DEBUG level through cells-log:

- ``fn.enter`` — qualified name + summarized arguments
- ``fn.exit`` — qualified name + summarized result + elapsed milliseconds
- ``fn.raise`` — qualified name + exception type + elapsed milliseconds
  (the exception is always re-raised unchanged)

INFO stays reserved for milestones (discovery, launch, lifecycle), so a
default run is quiet and ``the log level set to DEBUG`` turns the full
call trace on without code changes.

Summaries are deliberately lossy: strings are truncated, containers are
reported as type + size, mappings as key names only, and dataclasses /
objects as type names. Cookie values, expressions, and page content must
never reach the log through this decorator — if a value would be
sensitive in full, its summary must already be safe.
"""

from __future__ import annotations

import functools
import inspect
import time
from collections.abc import Callable
from typing import Any, TypeVar

from cells.log import get_logger


_MAX_STRING = 120
_MAX_KEYS = 10

F = TypeVar("F", bound=Callable[..., Any])


def summarize(value: Any) -> Any:
    """Return a log-safe, bounded summary of one value."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= _MAX_STRING:
            return value
        return value[:_MAX_STRING] + f"…<{len(value)} chars>"
    if isinstance(value, (bytes, bytearray)):
        return f"<bytes {len(value)}>"
    if isinstance(value, dict):
        keys = list(value)[:_MAX_KEYS]
        return f"<dict keys={keys}>"
    if isinstance(value, (list, tuple, set, frozenset)):
        return f"<{type(value).__name__} len={len(value)}>"
    return f"<{type(value).__name__}>"


def _arguments(func: Callable[..., Any], args: tuple, kwargs: dict) -> dict[str, Any]:
    try:
        bound = inspect.signature(func).bind_partial(*args, **kwargs)
        items = dict(bound.arguments)
    except (TypeError, ValueError):
        return {"args": summarize(args), "kwargs": summarize(kwargs)}
    # The first positional parameter of a method is the owner instance; its
    # identity adds noise and may carry state, so it is never logged.
    for name in ("self", "cls"):
        items.pop(name, None)
    # CDP evaluate and trusted text entry may contain credentials. Length
    # alone is useful for diagnostics; a truncated secret is still a secret.
    sensitive = {"expression", "script", "text", "value"}
    return {
        name: f"<redacted str len={len(value)}>"
        if name in sensitive and isinstance(value, str)
        else summarize(value)
        for name, value in items.items()
    }


def traced[F: Callable[..., Any]](func: F) -> F:
    """Decorate a sync or async function with DEBUG entry/exit logging."""

    logger = get_logger(f"cdp_buddy.trace.{func.__module__}")
    qualname = func.__qualname__

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            logger.debug("fn.enter", fn=qualname, arguments=_arguments(func, args, kwargs))
            started = time.perf_counter()
            try:
                result = await func(*args, **kwargs)
            except Exception as exc:
                logger.debug(
                    "fn.raise",
                    fn=qualname,
                    error=type(exc).__name__,
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                )
                raise
            logger.debug(
                "fn.exit",
                fn=qualname,
                result=summarize(result),
                elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            )
            return result

        return async_wrapper  # type: ignore[return-value]

    @functools.wraps(func)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        logger.debug("fn.enter", fn=qualname, arguments=_arguments(func, args, kwargs))
        started = time.perf_counter()
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            logger.debug(
                "fn.raise",
                fn=qualname,
                error=type(exc).__name__,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            )
            raise
        logger.debug(
            "fn.exit",
            fn=qualname,
            result=summarize(result),
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        return result

    return sync_wrapper  # type: ignore[return-value]
