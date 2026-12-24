"""Release version must come from the packaged source file."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from cdp_buddy import __version__
from cdp_buddy.version import __version__ as source_version


ROOT = Path(__file__).resolve().parents[2]


def test_version_is_available_without_installed_distribution() -> None:
    result = subprocess.run(
        [sys.executable, "-S", "-c", "from cdp_buddy import __version__; print(__version__)"],
        cwd=ROOT / "src",
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert result.stdout.strip() == source_version == __version__


def test_build_reads_the_same_version_source() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in config["project"]
    assert "version" in config["project"]["dynamic"]
    assert config["tool"]["hatch"]["version"]["path"] == "src/cdp_buddy/version.py"
