"""The SystemProbe port: what `mp doctor` needs to know about the machine."""

import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Protocol


class SystemProbe(Protocol):
    def python_version(self) -> tuple[int, int, int]: ...

    def which(self, name: str) -> str | None: ...

    def claude_auth_status(self) -> str | None:
        """Raw stdout of `claude auth status`, or None if it could not be run."""
        ...

    def gemini_auth_status(self) -> str | None:
        """Sanitized JSON status of the Gemini CLI OAuth login, or None if unreadable."""
        ...

    def agy_auth_status(self) -> str | None:
        """Stdout of `agy login --status` when signed in (exit 0), or None otherwise."""
        ...

    def yt_dlp_version(self) -> str | None: ...

    def chrome_available(self) -> bool:
        """Whether Playwright's `chrome` channel (the installed Google Chrome) can be launched."""
        ...


def _run(argv: list[str]) -> str | None:
    try:
        done = subprocess.run(
            argv, capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


class RealSystemProbe:
    def python_version(self) -> tuple[int, int, int]:
        info = sys.version_info
        return info.major, info.minor, info.micro

    def which(self, name: str) -> str | None:
        return shutil.which(name)

    def claude_auth_status(self) -> str | None:
        exe = shutil.which("claude")
        return _run([exe, "auth", "status"]) if exe else None

    def gemini_auth_status(self) -> str | None:
        if not shutil.which("gemini"):
            return None
        home = Path(os.environ.get("GEMINI_CLI_HOME") or Path.home())
        creds = home / ".gemini" / "oauth_creds.json"
        if not creds.is_file():
            return json.dumps({"loggedIn": False})
        try:
            data = json.loads(creds.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        logged_in = isinstance(data, dict) and bool(data.get("refresh_token") or data.get("access_token"))
        return json.dumps({"loggedIn": logged_in, "authMethod": "google" if logged_in else None})

    def agy_auth_status(self) -> str | None:
        exe = shutil.which("agy")
        return _run([exe, "login", "--status"]) if exe else None

    def yt_dlp_version(self) -> str | None:
        try:
            return importlib.metadata.version("yt-dlp")
        except importlib.metadata.PackageNotFoundError:
            return None

    def chrome_available(self) -> bool:
        candidates: list[str | None] = [
            shutil.which(n) for n in ("chrome", "google-chrome", "google-chrome-stable")
        ]
        if platform.system() == "Windows":
            for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                root = os.environ.get(var)
                if root:
                    candidates.append(str(Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"))
        elif platform.system() == "Darwin":
            candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        return any(c and Path(c).is_file() for c in candidates)
