"""Module entry point for `python -m cdp_buddy`."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from cdp_buddy import __version__
from cdp_buddy.mcp.cli import main as mcp_main


def main(argv: Sequence[str] | None = None) -> None:
    """Dispatch module execution to the selected product surface."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments == ["--version"]:
        print(__version__)
        return
    command = arguments[0] if arguments else "panel"
    remaining = arguments[1:]

    if command == "panel":
        try:
            from cdp_buddy.panel.cli import main as panel_main
        except ImportError:
            _print_panel_missing()
            raise SystemExit(2)
        panel_main(remaining)
        return

    if command == "mcp":
        mcp_main(remaining)
        return

    print(f"cdp-buddy: unknown command {command!r}", file=sys.stderr)
    print("usage: python -m cdp_buddy [panel|mcp] ...", file=sys.stderr)
    raise SystemExit(2)


def _print_panel_missing() -> None:
    print("cdp-buddy: panel extras are not installed", file=sys.stderr)
    print("install with: pip install 'cdp-buddy[panel]'", file=sys.stderr)
    print("or run the MCP server directly: python -m cdp_buddy.mcp.cli", file=sys.stderr)


if __name__ == "__main__":
    main()
