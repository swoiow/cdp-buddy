"""Cookie management with metadata-first, scoped operations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.contracts import CookieMetadata, CookieMutationResult, CookieRecord
from cdp_buddy.tracing import traced


class CookieManagerError(CDPError):
    """Raised when cookie input or scope is invalid."""


@dataclass(frozen=True, slots=True)
class CookieManagerSettings:
    """Limits and safe defaults for cookie operations."""

    max_returned_cookies: int = 200
    allow_partitioned: bool = False


class CookieManager:
    """Read and modify browser cookies through Storage domain commands.

    The manager is deliberately protocol-facing but not transport-facing: it
    works with any client that can send CDP commands to a browser target.
    """

    def __init__(
        self,
        client: Any,
        settings: CookieManagerSettings | None = None,
        tabs: Any = None,
    ) -> None:
        self.client = client
        self.settings = settings or CookieManagerSettings()
        self.tabs = tabs

    @traced
    async def list_cookies(
        self,
        *,
        browser_context_id: str | None = None,
        domains: Sequence[str] | None = None,
        include_values: bool = False,
    ) -> list[CookieMetadata] | list[CookieRecord]:
        """Return cookies for a browser context, optionally including values.

        Args:
            browser_context_id: Optional Chrome browser context.
            domains: Optional domain allowlist filter. Each entry may be an
                exact host (``www.example.com``), a leading-dot domain
                (``.example.com``), or a registrable domain (``example.com``);
                the latter two also match subdomains.
            include_values: Explicit opt-in to return cookie values.
        """
        params: dict[str, Any] = {}
        if browser_context_id is not None:
            params["browserContextId"] = browser_context_id
        result = await self.client.send("Storage.getCookies", params)
        cookies = result.get("cookies", [])
        if not isinstance(cookies, list):
            raise CookieManagerError("Storage.getCookies returned malformed cookies")

        allowed_domains = {domain.lower().lstrip(".") for domain in domains or () if domain}
        records: list[Any] = []
        for raw in cookies:
            metadata = self._metadata_from_raw(raw)
            cookie_domain = metadata.domain.lower().lstrip(".")
            if allowed_domains and not any(
                cookie_domain == allowed or cookie_domain.endswith("." + allowed)
                for allowed in allowed_domains
            ):
                continue
            if include_values:
                records.append(CookieRecord(metadata=metadata, value=str(raw.get("value", ""))))
            else:
                records.append(metadata)
            if len(records) >= self.settings.max_returned_cookies:
                break

        if len(records) >= self.settings.max_returned_cookies and len(records) < len(cookies):
            # This is not an error: callers receive a bounded page and can
            # narrow the domain filter for complete results.
            pass
        return records

    @traced
    async def set_cookies(
        self,
        cookies: Sequence[Mapping[str, Any]],
        *,
        browser_context_id: str | None = None,
    ) -> CookieMutationResult:
        """Set validated cookies in one Storage.setCookies operation."""
        if not cookies:
            raise CookieManagerError("at least one cookie is required")
        if len(cookies) > self.settings.max_returned_cookies:
            raise CookieManagerError("too many cookies in one mutation")

        validated = [self._validate_cookie(cookie, for_write=True) for cookie in cookies]
        params: dict[str, Any] = {"cookies": validated}
        if browser_context_id is not None:
            params["browserContextId"] = browser_context_id
        await self.client.send("Storage.setCookies", params)
        return CookieMutationResult(changed=True, count=len(validated))

    @traced
    async def delete_cookies(
        self,
        *,
        browser_context_id: str | None = None,
        domains: Sequence[str] | None = None,
        names: Sequence[str] | None = None,
        confirm: bool = False,
    ) -> CookieMutationResult:
        """Delete cookies by exact domain and optional name."""
        if not confirm:
            raise CookieManagerError("cookie deletion requires explicit confirmation")
        if not domains:
            raise CookieManagerError("cookie deletion requires at least one domain")

        existing = await self.list_cookies(
            browser_context_id=browser_context_id,
            domains=domains,
            include_values=False,
        )
        if isinstance(existing, list) is False:
            raise TypeError("unexpected cookie listing result")

        target_names = set(names or ())
        selected = [
            cookie for cookie in existing if not target_names or cookie.name in target_names
        ]
        if not selected:
            return CookieMutationResult(changed=False, count=0)

        # Network.deleteCookies is page-session scoped: sent at browser
        # level it returns -32601 (QA 2026-12-21). Route it through any
        # attached tab session; Storage has no per-cookie delete.
        session_id = None
        if self.tabs is not None and self.tabs.sessions:
            session_id = next(iter(self.tabs.sessions.values()))
        if session_id is None:
            raise CookieManagerError(
                "cookie deletion needs an attached tab session; "
                "attach_tab first, then retry delete_cookies"
            )
        for cookie in selected:
            params: dict[str, Any] = {"name": cookie.name, "domain": cookie.domain}
            if browser_context_id is not None:
                params["browserContextId"] = browser_context_id
            await self.client.send("Network.deleteCookies", params, session_id=session_id)

        return CookieMutationResult(changed=True, count=len(selected))

    def _metadata_from_raw(self, raw: Mapping[str, Any]) -> CookieMetadata:
        try:
            expires = raw.get("expires")
            same_site = raw.get("sameSite")
            return CookieMetadata(
                name=str(raw["name"]),
                domain=str(raw["domain"]),
                path=str(raw.get("path", "/")),
                secure=bool(raw.get("secure", False)),
                http_only=bool(raw.get("httpOnly", False)),
                same_site=str(same_site) if same_site is not None else None,
                session=bool(raw.get("session", False)),
                expires=float(expires) if expires is not None else None,
                partitioned=bool(raw.get("partitionKey") is not None),
            )
        except KeyError as exc:
            raise CookieManagerError(f"cookie is missing required field: {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise CookieManagerError(f"cookie contains invalid field: {exc}") from exc

    def _validate_cookie(self, cookie: Mapping[str, Any], *, for_write: bool) -> dict[str, Any]:
        try:
            name = str(cookie["name"])
            value = str(cookie.get("value", "")) if for_write else None
            domain = str(cookie["domain"])
            path = str(cookie.get("path", "/"))
        except KeyError as exc:
            raise CookieManagerError(f"cookie is missing required field: {exc}") from exc

        if not name or ":" in name:
            raise CookieManagerError("cookie name must be non-empty and must not contain ':'")
        if domain == "":
            raise CookieManagerError("cookie domain must not be empty")

        allowed_fields = {
            "name",
            "value",
            "domain",
            "path",
            "secure",
            "httpOnly",
            "sameSite",
            "expires",
            "partitionKey",
        }
        unknown = set(cookie) - allowed_fields
        if unknown:
            raise CookieManagerError(f"unsupported cookie fields: {sorted(unknown)}")

        normalized: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path,
        }
        for optional in ("secure", "httpOnly", "sameSite", "expires", "partitionKey"):
            if optional in cookie:
                if cookie[optional] is None:
                    continue
                normalized[optional] = cookie[optional]
        if "partitionKey" in normalized and not self.settings.allow_partitioned:
            raise CookieManagerError("partitioned cookies are disabled")
        return normalized
