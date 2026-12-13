"""The LLMBackend port and its CLI implementations (`agy`, `gemini`, and `claude`).

The pipeline never calls a paid API key: it runs the CLI on the user's subscription
(Google AI Pro via Antigravity CLI `agy` by default, or `claude -p` / `gemini -p`).
"""

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

Tier = Literal["fast", "strong", "strongest"]

DEFAULT_MODELS: dict[str, str] = {"fast": "haiku", "strong": "sonnet", "strongest": "opus"}
GEMINI_DEFAULT_MODELS: dict[str, str] = {"fast": "flash", "strong": "pro", "strongest": "pro"}
AGY_DEFAULT_MODELS: dict[str, str] = {
    "fast": "gemini-4-hydrogen-low",
    "strong": "gemini-4-neon-medium",
    "strongest": "gemini-4-neon-high",
}
USAGE_LIMIT_MARKERS = (
    "usage limit",
    "rate limit",
    "limit reached",
    "rate_limit",
    "resource_exhausted",
    "quota exceeded",
    "too many requests",
    "429",
)
_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


class LLMError(Exception):
    """The backend failed or returned something unusable."""


class UsageLimited(LLMError):  # noqa: N818  (named by the spec)
    """The subscription's usage window is spent. `reset_at` is None when the CLI did not say."""

    def __init__(self, message: str, reset_at: datetime | None = None):
        super().__init__(message)
        self.reset_at = reset_at


class LLMBackend(Protocol):
    def complete(
        self, task: str, prompt: str, schema: dict[str, Any], tier: Tier, images: tuple[Path, ...] = ()
    ) -> dict[str, Any]:
        """One structured completion. `task` names the system prompt file (`prompts/<task>.md`)."""
        ...


class ClaudeCliBackend:
    def __init__(
        self,
        prompts_dir: Path,
        *,
        models: dict[str, str] | None = None,
        timeout_seconds: float = 600,
        executable: str | None = None,
        tools: str = "",
        slots: threading.Semaphore | None = None,
    ):
        self.prompts_dir = prompts_dir
        self.models = {**DEFAULT_MODELS, **(models or {})}
        self.timeout_seconds = timeout_seconds
        self.executable = executable
        self.tools = tools  # `--tools` value: "" for pure text in/out, "WebSearch" for the search fallback
        self.slots = slots  # caps simultaneous `claude` processes when workers run in parallel

    def build_args(self, exe: str, task: str, schema: dict[str, Any], tier: Tier) -> list[str]:
        return [
            exe,
            "-p",
            "--model",
            self.models[tier],
            "--safe-mode",
            "--tools",
            self.tools,
            "--system-prompt-file",
            str(self.prompts_dir / f"{task}.md"),
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema),
            "--no-session-persistence",
        ]

    def complete(
        self, task: str, prompt: str, schema: dict[str, Any], tier: Tier, images: tuple[Path, ...] = ()
    ) -> dict[str, Any]:
        if images:
            raise LLMError("image input is not built yet (it arrives with the OCR phase)")
        exe = self.executable or shutil.which("claude")
        if not exe:
            raise LLMError("the `claude` CLI was not found on PATH: run `mp doctor`")
        try:
            with self.slots or contextlib.nullcontext():
                done = subprocess.run(
                    self.build_args(exe, task, schema, tier),
                    input=prompt.encode("utf-8"),  # bytes: text mode rewrites line endings on Windows
                    capture_output=True,
                    timeout=self.timeout_seconds,
                    check=False,
                )
        except subprocess.TimeoutExpired as err:
            raise LLMError(f"claude timed out after {self.timeout_seconds:.0f}s") from err
        except OSError as err:
            raise LLMError(f"could not run claude: {err}") from err
        return self._parse(
            done.returncode,
            done.stdout.decode("utf-8", errors="replace"),
            done.stderr.decode("utf-8", errors="replace"),
        )

    @staticmethod
    def _parse(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
        text = ""
        if isinstance(payload, dict):
            text = str(payload.get("result") or "")
        if returncode != 0 or not isinstance(payload, dict) or payload.get("is_error"):
            detail = (text or stderr or stdout).strip()[:500] or f"exit code {returncode}"
            if any(marker in detail.lower() for marker in USAGE_LIMIT_MARKERS):
                raise UsageLimited(detail)
            raise LLMError(f"claude failed: {detail}")
        structured = payload.get("structured_output") if isinstance(payload, dict) else None
        if not isinstance(structured, dict):
            raise LLMError("claude returned no structured_output (is --json-schema supported?)")
        return structured


def _extract_json_object(text: str) -> dict[str, Any]:
    """Extract a JSON object from a model's text response (handles optional markdown fences)."""
    stripped = text.strip()
    candidates: list[str] = [stripped]
    match = _FENCE_RE.search(stripped)
    if match:
        candidates.insert(0, match.group(1).strip())
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        candidates.append(stripped[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise LLMError(f"gemini returned invalid JSON (expected an object): {stripped[:300]}")


class GeminiCliBackend:
    """Runs `@google/gemini-cli` (`gemini -p`) on the user's Google AI Pro subscription."""

    def __init__(
        self,
        prompts_dir: Path,
        *,
        models: dict[str, str] | None = None,
        timeout_seconds: float = 600,
        executable: str | None = None,
        allowed_tools: tuple[str, ...] = (),
        slots: threading.Semaphore | None = None,
    ):
        self.prompts_dir = prompts_dir
        self.models = {**GEMINI_DEFAULT_MODELS, **(models or {})}
        self.timeout_seconds = timeout_seconds
        self.executable = executable
        self.allowed_tools = allowed_tools
        self.slots = slots  # caps simultaneous `gemini` processes when workers run in parallel

    def build_args(self, exe: str, tier: Tier) -> list[str]:
        args = [
            exe,
            "-p",
            "Follow the system instructions and respond with ONLY a single valid JSON object.",
            "--model",
            self.models[tier],
            "--output-format",
            "json",
        ]
        if self.allowed_tools:
            args.extend(["--allowed-tools", ",".join(self.allowed_tools)])
        return args

    def build_env(self, task: str) -> dict[str, str]:
        env = dict(os.environ)
        env["GEMINI_SYSTEM_MD"] = str(self.prompts_dir / f"{task}.md")
        env["NO_BROWSER"] = "true"
        return env

    @staticmethod
    def build_stdin(prompt: str, schema: dict[str, Any]) -> str:
        return (
            f"{prompt.rstrip()}\n\n"
            "---\n"
            "Output requirement: respond with ONLY a single valid JSON object conforming to this JSON Schema "
            "(no markdown code fences, no commentary):\n"
            f"{json.dumps(schema, ensure_ascii=False)}\n"
        )

    def complete(
        self, task: str, prompt: str, schema: dict[str, Any], tier: Tier, images: tuple[Path, ...] = ()
    ) -> dict[str, Any]:
        if images:
            raise LLMError("image input is not built yet (it arrives with the OCR phase)")
        exe = self.executable or shutil.which("gemini")
        if not exe:
            raise LLMError("the `gemini` CLI was not found on PATH: run `mp doctor`")
        stdin_text = self.build_stdin(prompt, schema)
        try:
            with self.slots or contextlib.nullcontext():
                done = subprocess.run(
                    self.build_args(exe, tier),
                    input=stdin_text.encode("utf-8"),  # bytes: text mode rewrites line endings on Windows
                    env=self.build_env(task),
                    capture_output=True,
                    timeout=self.timeout_seconds,
                    check=False,
                )
        except subprocess.TimeoutExpired as err:
            raise LLMError(f"gemini timed out after {self.timeout_seconds:.0f}s") from err
        except OSError as err:
            raise LLMError(f"could not run gemini: {err}") from err
        return self._parse(
            done.returncode,
            done.stdout.decode("utf-8", errors="replace"),
            done.stderr.decode("utf-8", errors="replace"),
        )

    @staticmethod
    def _parse(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
        payload: Any = None
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            # Some CLI versions print status lines before the JSON envelope.
            start = stdout.find("{")
            end = stdout.rfind("}")
            if start != -1 and end > start:
                with contextlib.suppress(json.JSONDecodeError):
                    payload = json.loads(stdout[start : end + 1])

        error_text = ""
        if isinstance(payload, dict) and payload.get("error"):
            err = payload["error"]
            error_text = str(err.get("message") or err) if isinstance(err, dict) else str(err)

        if returncode != 0 or not isinstance(payload, dict) or error_text:
            detail = (error_text or stderr or stdout).strip()[:500] or f"exit code {returncode}"
            if any(marker in detail.lower() for marker in USAGE_LIMIT_MARKERS):
                raise UsageLimited(detail)
            raise LLMError(f"gemini failed: {detail}")

        response = payload.get("response")
        if isinstance(response, dict):
            return response
        if isinstance(response, str) and response.strip():
            return _extract_json_object(response)
        raise LLMError("gemini returned an empty response")


class AgyCliBackend:
    """Runs the Antigravity CLI (`agy`) in headless `stream-json` mode on Google AI Pro."""

    def __init__(
        self,
        prompts_dir: Path,
        *,
        models: dict[str, str] | None = None,
        timeout_seconds: float = 600,
        executable: str | None = None,
        slots: threading.Semaphore | None = None,
    ):
        self.prompts_dir = prompts_dir
        self.models = {**AGY_DEFAULT_MODELS, **(models or {})}
        self.timeout_seconds = timeout_seconds
        self.executable = executable
        self.slots = slots  # caps simultaneous `agy` processes when workers run in parallel

    def build_args(self, exe: str, schema_path: Path, tier: Tier) -> list[str]:
        return [
            exe,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--model",
            self.models[tier],
            "--json-schema",
            str(schema_path),
        ]

    def build_stdin(self, task: str, prompt: str) -> str:
        prompt_file = self.prompts_dir / f"{task}.md"
        system = prompt_file.read_text(encoding="utf-8").strip() if prompt_file.is_file() else ""
        content = f"{system}\n\n---\n\n{prompt}" if system else prompt
        return json.dumps({"event": "user", "message": {"content": content}}, ensure_ascii=False) + "\n"

    def complete(
        self, task: str, prompt: str, schema: dict[str, Any], tier: Tier, images: tuple[Path, ...] = ()
    ) -> dict[str, Any]:
        if images:
            raise LLMError("image input is not built yet (it arrives with the OCR phase)")
        exe = self.executable or shutil.which("agy")
        if not exe:
            raise LLMError("the `agy` CLI was not found on PATH: run `mp doctor`")
        stdin_bytes = self.build_stdin(task, prompt).encode("utf-8")
        with tempfile.TemporaryDirectory(prefix="mp-agy-") as tmp:
            tmp_dir = Path(tmp)
            schema_path = tmp_dir / "schema.json"
            schema_path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
            try:
                with self.slots or contextlib.nullcontext():
                    done = subprocess.run(
                        self.build_args(exe, schema_path, tier),
                        input=stdin_bytes,
                        cwd=tmp_dir,  # empty dir: keeps agy from scanning the workspace
                        capture_output=True,
                        timeout=self.timeout_seconds,
                        check=False,
                    )
            except subprocess.TimeoutExpired as err:
                raise LLMError(f"agy timed out after {self.timeout_seconds:.0f}s") from err
            except OSError as err:
                raise LLMError(f"could not run agy: {err}") from err
        return self._parse(
            done.returncode,
            done.stdout.decode("utf-8", errors="replace"),
            done.stderr.decode("utf-8", errors="replace"),
        )

    @staticmethod
    def _parse(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
        result: dict[str, Any] | None = None
        for raw_line in stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(event, dict)
                and event.get("event") == "result"
                and isinstance(event.get("result"), dict)
            ):
                result = event["result"]

        error_text = str(result.get("error") or "") if isinstance(result, dict) else ""
        status = str(result.get("status") or "") if isinstance(result, dict) else ""
        if returncode != 0 or not isinstance(result, dict) or status != "SUCCESS" or error_text:
            detail = (error_text or stderr or stdout).strip()[:500] or f"exit code {returncode}"
            if any(marker in detail.lower() for marker in USAGE_LIMIT_MARKERS):
                raise UsageLimited(detail)
            raise LLMError(f"agy failed: {detail}")

        structured = result.get("structured_output")
        if isinstance(structured, dict):
            return structured
        response = result.get("response")
        if isinstance(response, str) and response.strip():
            return _extract_json_object(response)
        raise LLMError("agy returned no structured_output")
