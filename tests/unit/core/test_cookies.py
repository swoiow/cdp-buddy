"""Tests for cookie management contracts."""

from __future__ import annotations

import pytest

from cdp_buddy.core.cookies import CookieManager, CookieManagerError, CookieManagerSettings
from tests.support.fake_cdp import FakeCDPClient


@pytest.mark.asyncio
async def test_cookie_listing_defaults_to_metadata_and_can_filter_domains() -> None:
    manager = CookieManager(FakeCDPClient())
    cookies = await manager.list_cookies(domains=["example.test"])

    assert len(cookies) == 1
    cookie = cookies[0]
    assert cookie.name == "session"
    assert cookie.domain == "example.test"
    assert not hasattr(cookie, "value")


@pytest.mark.asyncio
async def test_cookie_values_require_explicit_opt_in() -> None:
    manager = CookieManager(FakeCDPClient())
    cookies = await manager.list_cookies(domains=["example.test"], include_values=True)

    assert cookies[0].metadata.name == "session"
    assert cookies[0].value == "secret"


@pytest.mark.asyncio
async def test_set_cookies_normalizes_supported_fields() -> None:
    client = FakeCDPClient()
    manager = CookieManager(client)
    result = await manager.set_cookies(
        [
            {
                "name": "theme",
                "value": "light",
                "domain": "example.test",
                "path": "/",
                "secure": True,
            }
        ]
    )

    assert result.changed is True
    assert result.count == 1
    assert client.commands[-1][0] == "Storage.setCookies"
    assert client.commands[-1][1]["cookies"][0]["value"] == "light"


@pytest.mark.asyncio
async def test_cookie_inputs_are_validated() -> None:
    manager = CookieManager(FakeCDPClient())

    with pytest.raises(CookieManagerError):
        await manager.set_cookies([{"domain": "example.test"}])

    with pytest.raises(CookieManagerError):
        await manager.set_cookies([{"name": "bad:name", "value": "x", "domain": "example.test"}])

    with pytest.raises(CookieManagerError):
        await manager.set_cookies(
            [{"name": "x", "value": "x", "domain": "example.test", "unknown": 1}]
        )


@pytest.mark.asyncio
async def test_cookie_deletion_requires_confirmation_and_scope() -> None:
    manager = CookieManager(FakeCDPClient())

    with pytest.raises(CookieManagerError):
        await manager.delete_cookies(domains=["example.test"])

    with pytest.raises(CookieManagerError):
        await manager.delete_cookies(confirm=True)


@pytest.mark.asyncio
async def test_cookie_deletion_deletes_selected_domain_cookies() -> None:
    client = FakeCDPClient()

    class TabsStub:
        sessions = {"tab-1": "session-1"}

    manager = CookieManager(client, tabs=TabsStub())
    result = await manager.delete_cookies(domains=["example.test"], names=["session"], confirm=True)

    assert result.changed is True
    assert result.count == 1
    # Network.deleteCookies is page-session scoped; browser-level sends
    # return -32601, so deletion must carry an attached session id.
    assert (
        "Network.deleteCookies",
        {"name": "session", "domain": "example.test"},
        "session-1",
    ) in client.commands

    with pytest.raises(CookieManagerError, match="attached tab session"):
        await CookieManager(FakeCDPClient()).delete_cookies(domains=["example.test"], confirm=True)


@pytest.mark.asyncio
async def test_partitioned_cookies_are_disabled_by_default() -> None:
    manager = CookieManager(FakeCDPClient())
    with pytest.raises(CookieManagerError):
        await manager.set_cookies(
            [
                {
                    "name": "part",
                    "value": "x",
                    "domain": "example.test",
                    "partitionKey": {"topLevelSite": "https://example.test"},
                }
            ]
        )

    scoped = CookieManager(FakeCDPClient(), CookieManagerSettings(allow_partitioned=True))
    result = await scoped.set_cookies(
        [
            {
                "name": "part",
                "value": "x",
                "domain": "example.test",
                "partitionKey": {"topLevelSite": "https://example.test"},
            }
        ]
    )
    assert result.count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["example.test", ".example.test", "EXAMPLE.TEST"])
async def test_cookie_domain_scope_includes_subdomains_not_suffix_lookalikes(domain: str) -> None:
    client = FakeCDPClient(
        cookie_response=[
            {"name": "root", "domain": ".example.test", "path": "/", "value": "root"},
            {"name": "child", "domain": "www.example.test", "path": "/", "value": "child"},
            {"name": "outside", "domain": "notexample.test", "path": "/", "value": "other"},
            {"name": "suffix", "domain": "example.test.evil.test", "path": "/", "value": "other"},
        ]
    )
    result = await CookieManager(client).list_cookies(domains=[domain])
    assert [cookie.name for cookie in result] == ["root", "child"]
