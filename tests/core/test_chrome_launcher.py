"""Tests for Chrome launch command construction."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from cdp_buddy.core.chrome_launcher import ChromeLauncher


class _FakeProcess:
    pid = 4242

    def poll(self) -> None:
        return None


def test_launch_command_splits_debugging_address_and_port(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """--remote-debugging-address takes a host only; the port is its own
    flag. Folding host:port into the address makes Chrome never listen."""
    executable = tmp_path / "chrome"
    executable.write_text("")
    captured: dict[str, Any] = {}

    def fake_popen(command: list[str], **kwargs: Any) -> _FakeProcess:
        captured["command"] = command
        return _FakeProcess()

    launcher = ChromeLauncher(home=tmp_path)
    monkeypatch.setattr("cdp_buddy.core.chrome_launcher.subprocess.Popen", fake_popen)
    monkeypatch.setattr(launcher, "_wait_until_ready", lambda origin: None)

    result = launcher.launch(
        executable=str(executable), headless=True, profile_dir=tmp_path / "profile"
    )

    command = captured["command"]
    assert "--remote-debugging-address=127.0.0.1" in command
    assert f"--remote-debugging-port={result.port}" in command
    assert not any(
        arg.startswith("--remote-debugging-address=") and arg.count(":") > 0 for arg in command
    )
