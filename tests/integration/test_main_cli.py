"""Tests for the `python -m cdp_buddy` dispatch surface."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from cdp_buddy.__main__ import main


ROOT = Path(__file__).resolve().parents[2]


def test_module_dispatch_helps_for_each_surface() -> None:
    for command in ("panel", "mcp"):
        result = subprocess.run(
            [sys.executable, "-m", "cdp_buddy", command, "--help"],
            cwd=ROOT / "src",
            capture_output=True,
            text=True,
            timeout=20,
        )

        assert result.returncode == 0, result.stderr
        assert "usage" in result.stdout.lower()


def test_module_dispatch_rejects_unknown_command() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "cdp_buddy", "does-not-exist"],
        cwd=ROOT / "src",
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 2
    assert "unknown command 'does-not-exist'" in result.stderr
    assert "usage: python -m cdp_buddy [panel|mcp] ..." in result.stderr


def test_module_dispatch_reports_missing_panel(capsys: pytest.CaptureFixture[str]) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "cdp_buddy.panel.cli":
            raise ImportError("simulated missing panel dependency")
        return real_import(name, *args, **kwargs)

    original_import = builtins.__import__
    builtins.__import__ = fake_import
    try:
        with pytest.raises(SystemExit) as excinfo:
            main(["panel"])
    finally:
        builtins.__import__ = original_import

    assert excinfo.value.code == 2
    output = capsys.readouterr()
    assert "panel extras are not installed" in output.err
    assert "python -m cdp_buddy.mcp.cli" in output.err


@pytest.mark.parametrize("surface", [[], ["mcp"], ["panel"]])
def test_cli_version_matches_source(surface: list[str]) -> None:
    from cdp_buddy import __version__

    result = subprocess.run(
        [sys.executable, "-m", "cdp_buddy", *surface, "--version"],
        cwd=ROOT / "src",
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert __version__ in result.stdout
