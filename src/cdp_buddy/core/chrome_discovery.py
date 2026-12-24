"""Local Chrome discovery without launching a browser."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from cdp_buddy.core.contracts import ChromeCandidate, ChromeDiscoveryResult
from cdp_buddy.tracing import traced


_WINDOWS_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Chromium\Application\chrome.exe",
    r"C:\Program Files (x86)\Chromium\Application\chrome.exe",
)

_MACOS_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)

_LINUX_CANDIDATE_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")


class ChromeDiscovery:
    """Find local Chrome-compatible executables and an advisory profile path.

    Discovery is read-only. It does not create directories, mutate PATH, or
    start any process.
    """

    def __init__(self, home: Path | str | None = None) -> None:
        self.home = Path(home) if home is not None else Path.home()

    @traced
    def discover(self) -> ChromeDiscoveryResult:
        """Return local executable candidates and a suggested profile directory."""
        candidates = tuple(self._candidates())
        selected = next((candidate.path for candidate in candidates if candidate.executable), None)
        return ChromeDiscoveryResult(
            platform=sys.platform,
            candidates=candidates,
            selected=selected,
            suggested_profile_dir=self._suggested_profile_dir(),
        )

    def _candidates(self) -> list[ChromeCandidate]:
        if sys.platform == "win32":
            return self._windows_candidates()
        if sys.platform == "darwin":
            return self._path_candidates(_MACOS_CANDIDATES)
        return self._linux_candidates()

    def _windows_candidates(self) -> list[ChromeCandidate]:
        results = self._path_candidates(_WINDOWS_CANDIDATES)
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            results.extend(
                self._path_candidates(
                    (
                        str(Path(local_app_data) / "Google/Chrome/Application/chrome.exe"),
                        str(Path(local_app_data) / "Chromium/Application/chrome.exe"),
                    )
                )
            )
        program_w6432 = os.environ.get("PROGRAMW6432")
        if program_w6432:
            results.extend(
                self._path_candidates(
                    (str(Path(program_w6432) / "Google/Chrome/Application/chrome.exe"),)
                )
            )
        return self._deduplicate(results)

    def _linux_candidates(self) -> list[ChromeCandidate]:
        results: list[ChromeCandidate] = []
        for name in _LINUX_CANDIDATE_NAMES:
            path = shutil.which(name)
            if path is not None:
                results.append(ChromeCandidate(path=path, source="path", executable=True))
            else:
                results.append(ChromeCandidate(path=name, source="path", executable=False))
        return results

    def _path_candidates(self, paths: tuple[str, ...]) -> list[ChromeCandidate]:
        return [
            ChromeCandidate(
                path=path,
                source="fixed-location",
                executable=Path(path).is_file() and os.access(path, os.X_OK),
            )
            for path in paths
        ]

    def _suggested_profile_dir(self) -> str | None:
        home_profile = self.home / "cdp-buddy" / "cdp-buddy-profile"
        if os.access(self.home, os.W_OK):
            return str(home_profile)
        return None

    @staticmethod
    def _deduplicate(candidates: list[ChromeCandidate]) -> list[ChromeCandidate]:
        seen: set[str] = set()
        result: list[ChromeCandidate] = []
        for candidate in candidates:
            normalized = str(Path(candidate.path))
            if normalized in seen:
                continue
            seen.add(normalized)
            result.append(candidate)
        return result
