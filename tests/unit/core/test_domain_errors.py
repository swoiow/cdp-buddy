"""Domain error contract."""


def test_all_domain_errors_surface_through_mcp_wrapper() -> None:
    """QA P0-05: every domain error must be a CDPError, or the MCP tool
    wrapper cannot surface it and the client sees a generic failure."""
    from cdp_buddy.cdp import CDPError
    from cdp_buddy.core.chrome_launcher import ChromeLaunchError
    from cdp_buddy.core.cookies import CookieManagerError
    from cdp_buddy.core.dom_query import DomQueryError
    from cdp_buddy.core.observe import ObservationCenterError
    from cdp_buddy.core.page import PageDriverError
    from cdp_buddy.core.tabs import TabManagerError

    for error in (
        ChromeLaunchError,
        CookieManagerError,
        DomQueryError,
        ObservationCenterError,
        PageDriverError,
        TabManagerError,
    ):
        assert issubclass(error, CDPError), error
