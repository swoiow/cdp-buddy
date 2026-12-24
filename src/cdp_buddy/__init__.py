"""CDP DevTools backend package."""

from importlib import metadata


def package_version() -> str:
    """Report the installed distribution version; never guess for source trees."""
    try:
        return metadata.version("cdp-buddy")
    except metadata.PackageNotFoundError:
        return "unknown"
