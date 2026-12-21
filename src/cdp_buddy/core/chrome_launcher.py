"""Launch a dedicated Chrome process with a CDP debugging endpoint."""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx

from cdp_buddy.cdp import CDPError
from cdp_buddy.core.chrome_discovery import ChromeDiscovery
from cdp_buddy.core.contracts import ChromeLaunchResult
from cdp_buddy.tracing import traced


class ChromeLaunchError(CDPError):
    """Chrome could not be launched or its CDP endpoint did not become ready."""


class ChromeLauncher:
    """Own a Chrome child process and its dynamically selected CDP origin."""

    def __init__(
        self,
        *,
        home: Path | str | None = None,
        project_dir: Path | str | None = None,
        start_timeout: float = 15.0,
    ) -> None:
        self.home = Path(home) if home is not None else Path.home()
        self.project_dir = Path(project_dir) if project_dir is not None else Path.cwd()
        self.start_timeout = start_timeout
        self.process: subprocess.Popen[bytes] | None = None

    @traced
    def launch(
        self,
        *,
        executable: str | None = None,
        port: int | str | None = None,
        profile_dir: Path | str | None = None,
        headless: bool = False,
        connect: bool = False,
        extra_args: list[str] | None = None,
    ) -> ChromeLaunchResult:
        """Start Chrome and wait until its CDP HTTP endpoint is ready."""
        if self.process is not None and self.process.poll() is None:
            raise ChromeLaunchError("a launched Chrome process is already running")

        chrome_path = executable or self._selected_chrome()
        if not chrome_path:
            raise ChromeLaunchError("no executable Chrome candidate was found")
        if not Path(chrome_path).is_file():
            raise ChromeLaunchError(f"Chrome executable does not exist: {chrome_path}")

        host = self._select_bind_host(port)
        selected_port = self._select_available_port(host, port if port is not None else None)
        selected_profile = profile_dir or self._default_profile_dir()
        profile = Path(selected_profile)
        try:
            profile.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ChromeLaunchError(f"cannot create Chrome profile directory: {profile}") from exc

        origin = f"http://127.0.0.1:{selected_port}"
        command = [
            chrome_path,
            "--disable-crash-reporter",
            "--disable-crashpad",
            f"--remote-debugging-address={host}",
            f"--remote-debugging-port={selected_port}",
            f"--user-data-dir={profile}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if headless:
            command.extend(("--headless=new", "--disable-gpu"))
        if connect:
            command.append("--no-startup-window")
        if extra_args:
            command.extend(extra_args)

        try:
            self.process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ChromeLaunchError(f"cannot start Chrome: {exc}") from exc

        try:
            self._wait_until_ready(origin)
        except BaseException:
            self.stop()
            raise

        return ChromeLaunchResult(
            executable=chrome_path,
            profile_dir=str(profile),
            host=host,
            port=selected_port,
            chrome_origin=origin,
            dynamic_port=port is None,
            headless=headless,
            pid=self.process.pid,
        )

    @traced
    def stop(self) -> dict[str, Any]:
        """Terminate the owned Chrome process and clear launch state."""
        process = self.process
        if process is None:
            return {"stopped": False, "running": False, "returnCode": None}
        self.process = None
        if process.poll() is not None:
            return {"stopped": False, "running": False, "returnCode": process.returncode}

        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        return {"stopped": True, "running": False, "returnCode": process.returncode}

    def _selected_chrome(self) -> str | None:
        return ChromeDiscovery(home=self.home).discover().selected

    def _default_profile_dir(self) -> Path:
        home_profile = self.home / "cdp-buddy" / "cdp-buddy-profile"
        try:
            home_profile.mkdir(parents=True, exist_ok=True)
            return home_profile
        except OSError:
            return self.project_dir / "cdp-buddy" / "cdp-buddy-profile"

    @staticmethod
    def _select_bind_host(port: int | str | None) -> str:
        """Resolve the Chrome debug bind address without weakening defaults.

        Loopback remains the safe default. Setting an explicit port requests a
        non-loopback bind; empty-string port is the explicit consent form.
        """
        if isinstance(port, str):
            if port.strip().lower() in {"", "all", "any", "0.0.0.0"}:
                return "0.0.0.0"
            if port.strip() == "127.0.0.1":
                return "127.0.0.1"
            raise ChromeLaunchError(
                "invalid Chrome debugging bind: use a numeric port for loopback "
                'or port="" for 0.0.0.0'
            )
        return "127.0.0.1"

    @staticmethod
    def _select_available_port(host: str, requested: int | None) -> int:
        if requested is not None:
            if not 1 <= requested <= 65535:
                raise ChromeLaunchError(f"invalid Chrome debugging port: {requested}")
            return requested

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind((host, 0))
            return int(server.getsockname()[1])

    def _wait_until_ready(self, origin: str) -> None:
        deadline = time.monotonic() + self.start_timeout
        url = urljoin(origin + "/", "json/version")
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self.process is not None and self.process.poll() is not None:
                raise ChromeLaunchError(
                    f"Chrome exited during startup with code {self.process.returncode}"
                )
            try:
                # CDP is local control traffic; never route readiness probes
                # through system or user proxy environment variables.
                response = httpx.get(url, timeout=0.5, trust_env=False)
                if response.status_code == 200:
                    return
                last_error = RuntimeError(
                    f"Chrome /json/version returned HTTP {response.status_code}"
                )
            except httpx.HTTPError as exc:
                last_error = exc
            time.sleep(0.1)
        raise ChromeLaunchError(f"Chrome CDP endpoint was not ready: {last_error}")


def chrome_command_help() -> str:
    """Return platform guidance for manual Chrome debugging launches."""
    if sys.platform == "win32":
        return "chrome --remote-debugging-port=9222 --user-data-dir=..."
    return "google-chrome --remote-debugging-port=9222 --user-data-dir=..."
