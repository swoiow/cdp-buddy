"""Command-line entry point for the CDP Buddy MCP server."""

from __future__ import annotations

from collections.abc import Sequence

from cells.cli.app import App
from cells.cli.command import Argument
from cells.cli.converters import parse_human_int
from cells.log import LogConfig, configure_logging

from cdp_buddy import package_version
from cdp_buddy.mcp.server import serve as serve_server


app = App(
    "cdp-buddy-mcp",
    version=package_version(),
    description="Run the CDP Buddy MCP server on stdio.",
)


def configure_text_logging() -> None:
    """Configure cells-log for human-readable MCP console diagnostics."""
    configure_logging(LogConfig(app_name="cdp-buddy", format="text", console_color=False))


@app.command(description="Run the stdio MCP server")
def serve(
    chrome_host: str = Argument(
        default="127.0.0.1",
        env="CDP_BUDDY_CHROME_HOST",
        help="Chrome debugging host",
    ),
    chrome_port: int = Argument(
        default=9222,
        env="CDP_BUDDY_CHROME_PORT",
        parse=parse_human_int,
        help="Chrome --remote-debugging-port",
    ),
) -> None:
    """Start the stdio MCP server for the selected Chrome endpoint."""
    configure_text_logging()
    origin = f"http://{chrome_host}:{chrome_port}"
    serve_server(origin)


def main(argv: Sequence[str] | None = None) -> None:
    """Run the CLI and translate the exit status to process semantics."""
    raise SystemExit(app.run(argv, machine=True))


if __name__ == "__main__":
    main()
