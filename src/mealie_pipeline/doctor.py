"""`mp doctor`: check by check, is the setup in place? Pure logic over the adapters."""

import json
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from mealie_pipeline.adapters import Adapters
from mealie_pipeline.cuisine import CuisineRules, MealRules
from mealie_pipeline.errors import MealieAuthError, MealieError, MealieUnreachableError
from mealie_pipeline.sessions import (
    SessionStatus,
    cookies_file,
    load_platforms,
    logins_file,
    session_statuses,
)
from mealie_pipeline.settings import Settings
from mealie_pipeline.tagging import TagRules, match_existing

Status = Literal["ok", "fail", "warn", "skip"]
MIN_PYTHON = (3, 12)


@dataclass
class Check:
    status: Status
    name: str
    detail: str = ""
    hint: str = ""


def run_doctor(
    adapters: Adapters,
    settings: Settings,
    workspace: Path | None = None,
    now: datetime | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[Check]:
    system = adapters.system
    checks = [
        _python(system),
        _ffmpeg(system),
        _llm(system, settings.llm.provider),
        _chrome(system),
        _yt_dlp(system),
    ]
    if workspace is not None:
        checks += _sessions(workspace, now or datetime.now(UTC))
    checks += _mealie(adapters, settings, workspace, clock)
    return checks


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == "fail" for c in checks) else 0


def _python(system) -> Check:
    major, minor, micro = system.python_version()
    name = f"Python {major}.{minor}.{micro}"
    if (major, minor) >= MIN_PYTHON:
        return Check("ok", name)
    return Check("fail", name, "needs 3.12 or newer", "install Python 3.12 and run `uv sync`")


def _ffmpeg(system) -> Check:
    path = system.which("ffmpeg")
    if path:
        return Check("ok", "ffmpeg", path)
    return Check(
        "fail", "ffmpeg", "not found on PATH", "run `winget install Gyan.FFmpeg`, then open a new terminal"
    )


def _llm(system, provider: str = "agy", environ: Mapping[str, str] | None = None) -> Check:
    if provider == "claude":
        return _claude(system, environ)
    if provider == "gemini":
        return _gemini(system, environ)
    return _agy(system, environ)


def _agy(system, environ: Mapping[str, str] | None = None) -> Check:
    """The CLI must use the Google AI Pro subscription via `agy login`, never an API key."""
    env = os.environ if environ is None else environ
    login_hint = (
        "run `agy login` (or `agy login --no-browser` in a container) with your Google AI Pro account"
    )
    if not system.which("agy"):
        return Check(
            "fail",
            "agy CLI",
            "not found on PATH",
            f"install Antigravity CLI (https://antigravity.google), then {login_hint}",
        )
    api_key_var = next((k for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY") if env.get(k)), None)
    if api_key_var:
        return Check(
            "fail",
            "agy CLI",
            f"{api_key_var} is set: agy could bill the API instead of your Google AI Pro subscription",
            f"remove {api_key_var} from the environment",
        )
    raw = system.agy_auth_status()
    detail = (raw or "").strip().splitlines()[0] if (raw or "").strip() else ""
    if detail:
        return Check("ok", "agy CLI", detail)
    return Check("fail", "agy CLI", "not logged in (`agy login --status` failed)", login_hint)


def _gemini(system, environ: Mapping[str, str] | None = None) -> Check:
    """The CLI must use the Google AI Pro subscription via OAuth (`~/.gemini/oauth_creds.json`),
    never an API key (`GEMINI_API_KEY` / `GOOGLE_API_KEY`)."""
    env = os.environ if environ is None else environ
    login_hint = "run `gemini` once and choose 'Login with Google' with your Google AI Pro account"
    if not system.which("gemini"):
        return Check(
            "fail",
            "gemini CLI",
            "not found on PATH",
            f"install `@google/gemini-cli` (`npm install -g @google/gemini-cli`), then {login_hint}",
        )
    api_key_var = next((k for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY") if env.get(k)), None)
    if api_key_var:
        return Check(
            "fail",
            "gemini CLI",
            f"{api_key_var} is set: gemini would bill the API instead of your Google AI Pro subscription",
            f"remove {api_key_var} from the environment",
        )
    raw = system.gemini_auth_status()
    try:
        parsed = json.loads(raw or "")
        logged_in = isinstance(parsed, dict) and bool(parsed.get("loggedIn"))
    except (ValueError, AttributeError):
        logged_in = False
    if logged_in:
        return Check("ok", "gemini CLI", "logged in with Google account (OAuth)")
    return Check(
        "fail",
        "gemini CLI",
        "not logged in (missing ~/.gemini/oauth_creds.json)",
        login_hint,
    )


def _claude(system, environ: Mapping[str, str] | None = None) -> Check:
    """The CLI must use the Claude Pro subscription: a `claude` login, or the long-lived subscription
    token of `claude setup-token` in CLAUDE_CODE_OAUTH_TOKEN (the container). Never an API key."""
    env = os.environ if environ is None else environ
    login_hint = "run `claude` once and log in with your Claude Pro account (not an API key)"
    if not system.which("claude"):
        return Check("fail", "claude CLI", "not found on PATH", f"install Claude Code, then {login_hint}")
    if env.get("ANTHROPIC_API_KEY"):
        return Check(
            "fail",
            "claude CLI",
            "ANTHROPIC_API_KEY is set: claude would bill the API instead of the Pro subscription",
            "remove ANTHROPIC_API_KEY from the environment",
        )
    raw = system.claude_auth_status()
    try:
        method = json.loads(raw or "").get("authMethod")
    except (ValueError, AttributeError):
        method = None
    if method == "claude.ai":
        return Check("ok", "claude CLI", "logged in with a subscription (claude.ai)")
    if env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return Check("ok", "claude CLI", "subscription token from CLAUDE_CODE_OAUTH_TOKEN")
    if method is None:
        return Check("fail", "claude CLI", "could not read `claude auth status`", login_hint)
    return Check("fail", "claude CLI", f"not using a subscription login (authMethod: {method})", login_hint)


def _chrome(system) -> Check:
    if system.chrome_available():
        return Check("ok", "Playwright Chrome", "Google Chrome found")
    return Check("fail", "Playwright Chrome", "Google Chrome not found", "install Google Chrome")


def _yt_dlp(system) -> Check:
    version = system.yt_dlp_version()
    if version:
        return Check("ok", f"yt-dlp {version}")
    return Check("fail", "yt-dlp", "not installed", "run `uv sync`")


def _sessions(workspace: Path, now: datetime) -> list[Check]:
    """One line per platform: logged in or not, how long ago, when the session cookie expires.

    Reads only cookie names and expiry dates; values never reach the output."""
    cookies, logins = cookies_file(workspace), logins_file(workspace)
    text = cookies.read_text(encoding="utf-8") if cookies.is_file() else None
    seen = json.loads(logins.read_text(encoding="utf-8")) if logins.is_file() else {}
    return [_session(s, seen) for s in session_statuses(text, seen, load_platforms(workspace), now)]


def _session(status: SessionStatus, logins: dict[str, str]) -> Check:
    name = f"{status.platform} session"
    hint = f"run `mp login {status.platform}`"
    if not status.logged_in:
        detail = "expired" if status.platform in logins else "not logged in"
        return Check("warn", name, f"{detail} ({hint} to collect private lists)")
    if status.age_days is None:
        detail = "logged in"
    elif status.age_days == 0:
        detail = "logged in today"
    else:
        detail = f"logged in {status.age_days} day{'s' if status.age_days != 1 else ''} ago"
    if status.expires_in_days is not None:
        detail += f", cookies expire in {status.expires_in_days} days"
    return Check("ok", name, detail)


def _mealie(
    adapters: Adapters,
    settings: Settings,
    workspace: Path | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[Check]:
    mealie = adapters.mealie
    if not settings.mealie_url or not settings.mealie_token:
        missing = [
            n
            for n, v in (("MEALIE_URL", settings.mealie_url), ("MEALIE_TOKEN", settings.mealie_token))
            if not v
        ]
        return [
            Check(
                "fail",
                "Mealie settings",
                f"{' and '.join(missing)} not set",
                "copy .env.example to .env and fill them in",
            )
        ]

    reach = f"Mealie reachable at {settings.mealie_url}"
    started = clock()
    try:
        version = mealie.about().version
    except MealieUnreachableError as err:
        return [
            Check("fail", reach, str(err), "Tailscale connected? Is the Mealie PC on?"),
            Check("skip", "Mealie token", "needs Mealie to be reachable"),
            Check("skip", "Mealie catalog", "needs Mealie to be reachable"),
        ]
    except MealieError as err:
        return [
            Check("fail", reach, str(err), "check MEALIE_URL points at Mealie"),
            Check("skip", "Mealie token", "needs Mealie to be reachable"),
            Check("skip", "Mealie catalog", "needs Mealie to be reachable"),
        ]
    elapsed = clock() - started
    slow = elapsed > settings.mealie.timeout_seconds / 2
    detail = f"{version}, answered in {elapsed:.2f} s" + (" (slow)" if slow else "")
    checks = [Check("warn" if slow else "ok", reach, detail)]

    try:
        me = mealie.whoami()
    except MealieAuthError:
        return checks + [
            Check(
                "fail",
                "Mealie token",
                "rejected (401)",
                "create a new token in Mealie under Profile -> API Tokens and put it in .env as MEALIE_TOKEN",
            ),
            Check("skip", "Mealie catalog", "needs a valid token"),
        ]
    except MealieError as err:
        return checks + [
            Check("fail", "Mealie token", str(err), "check MEALIE_URL and MEALIE_TOKEN"),
            Check("skip", "Mealie catalog", "needs a valid token"),
        ]
    checks.append(Check("ok", "Mealie token", me.username))

    try:
        catalog = mealie.catalog()
    except MealieError as err:
        return checks + [Check("fail", "Mealie catalog", str(err), "check the token's permissions")]
    counts = f"{len(catalog.tags)} tags, {len(catalog.foods)} foods, {len(catalog.units)} units"
    checks.append(Check("ok", "Mealie catalog", counts))
    existing = [t.name for t in catalog.tags]
    return checks + _tag_rules(workspace, existing) + _approved_tags(workspace, existing)


def _tag_rules(workspace: Path | None, existing: list[str]) -> list[Check]:
    """Tag rules that name a tag Mealie does not have (such a rule never applies)."""
    path = workspace / "config" / "tag_rules.yaml" if workspace is not None else None
    if path is None or not path.is_file():
        return []
    missing = sorted({t for t in TagRules.load(path).tag_names() if match_existing(t, existing) is None})
    if not missing:
        return [Check("ok", "Tag rules", "every rule names an existing tag")]
    noun = "rule names a tag" if len(missing) == 1 else "rules name tags"
    return [Check("warn", "Tag rules", f"{len(missing)} {noun} missing from Mealie: {', '.join(missing)}")]


def _approved_tags(workspace: Path | None, existing: list[str]) -> list[Check]:
    """Approved cuisine, region and meal tags Mealie lacks: created on first use, so only a warning."""
    if workspace is None:
        return []
    config = workspace / "config"
    names: list[str] = []
    if (config / "cuisine_tags.yaml").is_file():
        names += CuisineRules.load(config / "cuisine_tags.yaml").all_tags()
    if (config / "meal_tags.yaml").is_file():
        names += MealRules.load(config / "meal_tags.yaml").tags
    if not names:
        return []
    missing = [n for n in dict.fromkeys(names) if match_existing(n, existing) is None]
    if not missing:
        return [Check("ok", "Approved tags", "every cuisine, region and meal tag exists")]
    return [
        Check(
            "warn",
            "Approved tags",
            f"{len(missing)} not in Mealie yet (created when first used): {', '.join(missing)}",
        )
    ]


def render(checks: list[Check]) -> str:
    labels = {"ok": " OK ", "fail": "FAIL", "warn": "WARN", "skip": "SKIP"}
    lines = []
    for c in checks:
        line = f"[{labels[c.status]}] {c.name}"
        if c.detail:
            line += f": {c.detail}"
        lines.append(line)
        if c.hint and c.status == "fail":
            lines.append(f"       fix: {c.hint}")
    return "\n".join(lines)
