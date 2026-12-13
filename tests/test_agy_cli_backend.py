"""AgyCliBackend against a stub `agy` that replays recorded `--output-format stream-json` events."""

import json
import os
import stat
import sys

import pytest

from mealie_pipeline.adapters import build_adapters
from mealie_pipeline.adapters.llm import (
    AgyCliBackend,
    ClaudeCliBackend,
    GeminiCliBackend,
    LLMError,
    UsageLimited,
)
from mealie_pipeline.adapters.search import AgyWebSearch, ClaudeWebSearch, GeminiWebSearch
from mealie_pipeline.settings import LlmSettings, Settings

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}}

STUB = """\
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
schema_content = None
if "--json-schema" in argv:
    schema_path = Path(argv[argv.index("--json-schema") + 1])
    if schema_path.is_file():
        schema_content = json.loads(schema_path.read_text(encoding="utf-8"))
record = {
    "argv": argv,
    "stdin": sys.stdin.buffer.read().decode("utf-8"),
    "schema": schema_content,
}
open(os.environ["AGY_STUB_RECORD"], "w", encoding="utf-8").write(json.dumps(record))
sys.stdout.buffer.write(open(os.environ["AGY_STUB_REPLY"], "rb").read())
sys.exit(int(os.environ.get("AGY_STUB_EXIT", "0")))
"""


@pytest.fixture
def agy_stub(tmp_path, monkeypatch):
    """An `agy` executable first on PATH; `reply(...)` sets the NDJSON events it prints."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "stub_agy.py"
    script.write_text(STUB, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "agy.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        launcher = bin_dir / "agy"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AGY_STUB_RECORD", str(tmp_path / "agy_record.json"))
    reply_file = tmp_path / "agy_reply.jsonl"
    monkeypatch.setenv("AGY_STUB_REPLY", str(reply_file))

    class Stub:
        def reply(self, result_payload: dict, exit_code: int = 0):
            lines = [
                json.dumps({"event": "init", "conversation_id": "test-conv", "init": {}}),
                json.dumps({"event": "result", "result": result_payload}),
            ]
            reply_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            monkeypatch.setenv("AGY_STUB_EXIT", str(exit_code))

        def recorded(self):
            return json.loads((tmp_path / "agy_record.json").read_text(encoding="utf-8"))

    return Stub()


def backend(tmp_path):
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "extract.md").write_text("System rules for extract.", encoding="utf-8")
    return AgyCliBackend(prompts)


def test_success_returns_structured_output_and_streams_ndjson_stdin(agy_stub, tmp_path):
    agy_stub.reply({"status": "SUCCESS", "structured_output": {"ok": True}})

    result = backend(tmp_path).complete("extract", "Zutaten: Möhren – 2 Stück\n", SCHEMA, "strong")

    assert result == {"ok": True}
    recorded = agy_stub.recorded()
    argv = recorded["argv"]
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--disable-slash-commands" in argv
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-medium"
    assert recorded["schema"] == SCHEMA
    msg = json.loads(recorded["stdin"].strip())
    assert msg["event"] == "user"
    assert "System rules for extract." in msg["message"]["content"]
    assert "Zutaten: Möhren – 2 Stück" in msg["message"]["content"]


@pytest.mark.parametrize(
    ("tier", "model"),
    [
        ("fast", "gemini-4-hydrogen-low"),
        ("strong", "gemini-4-neon-medium"),
        ("strongest", "gemini-4-neon-high"),
    ],
)
def test_tier_picks_the_agy_model(agy_stub, tmp_path, tier, model):
    agy_stub.reply({"status": "SUCCESS", "structured_output": {}})

    backend(tmp_path).complete("extract", "x", SCHEMA, tier)

    argv = agy_stub.recorded()["argv"]
    assert argv[argv.index("--model") + 1] == model


def test_error_status_raises_llm_error(agy_stub, tmp_path):
    agy_stub.reply({"status": "ERROR", "error": "authentication required"}, exit_code=1)

    with pytest.raises(LLMError, match="authentication required"):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_quota_or_429_raises_usage_limited(agy_stub, tmp_path):
    agy_stub.reply({"status": "ERROR", "error": "429 RESOURCE_EXHAUSTED: quota exceeded"}, exit_code=1)

    with pytest.raises(UsageLimited):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_missing_structured_output_falls_back_to_json_response(agy_stub, tmp_path):
    agy_stub.reply({"status": "SUCCESS", "response": '{"ok": true}'})

    assert backend(tmp_path).complete("extract", "x", SCHEMA, "fast") == {"ok": True}


def test_missing_agy_executable_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(LLMError, match="not found on PATH"):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_build_adapters_defaults_to_agy_and_supports_gemini_and_claude(tmp_path):
    agy_adapters = build_adapters(Settings(), tmp_path)
    assert isinstance(agy_adapters.llm, AgyCliBackend)
    assert isinstance(agy_adapters.search_fallback, AgyWebSearch)

    gemini_adapters = build_adapters(Settings(llm=LlmSettings(provider="gemini")), tmp_path)
    assert isinstance(gemini_adapters.llm, GeminiCliBackend)
    assert isinstance(gemini_adapters.search_fallback, GeminiWebSearch)

    claude_adapters = build_adapters(Settings(llm=LlmSettings(provider="claude")), tmp_path)
    assert isinstance(claude_adapters.llm, ClaudeCliBackend)
    assert isinstance(claude_adapters.search_fallback, ClaudeWebSearch)
