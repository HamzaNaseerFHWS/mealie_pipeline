"""GeminiCliBackend against a stub `gemini` that replays recorded `--output-format json` results."""

import json
import os
import stat
import sys

import pytest

from mealie_pipeline.adapters import build_adapters
from mealie_pipeline.adapters.llm import ClaudeCliBackend, GeminiCliBackend, LLMError, UsageLimited
from mealie_pipeline.adapters.search import ClaudeWebSearch, GeminiWebSearch
from mealie_pipeline.settings import LlmSettings, Settings

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}}

STUB = """\
import json, os, sys
record = {
    "argv": sys.argv[1:],
    "stdin": sys.stdin.buffer.read().decode("utf-8"),
    "system_md": os.environ.get("GEMINI_SYSTEM_MD"),
    "no_browser": os.environ.get("NO_BROWSER"),
}
open(os.environ["GEMINI_STUB_RECORD"], "w", encoding="utf-8").write(json.dumps(record))
sys.stdout.buffer.write(open(os.environ["GEMINI_STUB_REPLY"], "rb").read())
sys.exit(int(os.environ.get("GEMINI_STUB_EXIT", "0")))
"""


@pytest.fixture
def gemini_stub(tmp_path, monkeypatch):
    """A `gemini` executable first on PATH; `reply(...)` sets what it prints."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "stub_gemini.py"
    script.write_text(STUB, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "gemini.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        launcher = bin_dir / "gemini"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GEMINI_STUB_RECORD", str(tmp_path / "gemini_record.json"))
    reply_file = tmp_path / "gemini_reply.json"
    monkeypatch.setenv("GEMINI_STUB_REPLY", str(reply_file))

    class Stub:
        def reply(self, payload, exit_code=0):
            body = payload if isinstance(payload, str) else json.dumps(payload)
            reply_file.write_text(body, encoding="utf-8")
            monkeypatch.setenv("GEMINI_STUB_EXIT", str(exit_code))

        def recorded(self):
            return json.loads((tmp_path / "gemini_record.json").read_text(encoding="utf-8"))

    return Stub()


def backend(tmp_path):
    return GeminiCliBackend(tmp_path / "prompts")


def test_success_parses_json_response_and_sets_system_prompt_and_no_browser(gemini_stub, tmp_path):
    gemini_stub.reply({"response": '{"ok": true}', "stats": {"totalTokens": 42}})

    result = backend(tmp_path).complete("extract", "Zutaten: Möhren – 2 Stück\n", SCHEMA, "strong")

    assert result == {"ok": True}
    recorded = gemini_stub.recorded()
    assert "Zutaten: Möhren – 2 Stück" in recorded["stdin"]
    assert json.dumps(SCHEMA) in recorded["stdin"]
    assert recorded["system_md"] == str(tmp_path / "prompts" / "extract.md")
    assert recorded["no_browser"] == "true"
    assert recorded["argv"][0] == "-p"
    assert "--model" in recorded["argv"]
    assert recorded["argv"][recorded["argv"].index("--model") + 1] == "pro"
    assert recorded["argv"][recorded["argv"].index("--output-format") + 1] == "json"


def test_markdown_fenced_json_response_is_extracted(gemini_stub, tmp_path):
    gemini_stub.reply({"response": 'Here is the JSON:\n```json\n{"ok": true}\n```'})

    assert backend(tmp_path).complete("extract", "x", SCHEMA, "fast") == {"ok": True}


@pytest.mark.parametrize(("tier", "model"), [("fast", "flash"), ("strong", "pro"), ("strongest", "pro")])
def test_tier_picks_the_gemini_model_alias(gemini_stub, tmp_path, tier, model):
    gemini_stub.reply({"response": "{}"})

    backend(tmp_path).complete("extract", "x", SCHEMA, tier)

    argv = gemini_stub.recorded()["argv"]
    assert argv[argv.index("--model") + 1] == model


def test_error_payload_raises_llm_error(gemini_stub, tmp_path):
    gemini_stub.reply({"error": {"message": "Authentication required"}})

    with pytest.raises(LLMError, match="Authentication required"):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_non_zero_exit_raises_llm_error(gemini_stub, tmp_path):
    gemini_stub.reply({"error": "crashed"}, exit_code=2)

    with pytest.raises(LLMError, match="crashed"):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_quota_or_429_raises_usage_limited(gemini_stub, tmp_path):
    gemini_stub.reply({"error": {"message": "429 RESOURCE_EXHAUSTED: quota exceeded"}}, exit_code=1)

    with pytest.raises(UsageLimited):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_invalid_json_in_response_is_an_error(gemini_stub, tmp_path):
    gemini_stub.reply({"response": "just plain prose without any object"})

    with pytest.raises(LLMError, match="invalid JSON"):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_empty_response_is_an_error(gemini_stub, tmp_path):
    gemini_stub.reply({"response": ""})

    with pytest.raises(LLMError, match="empty response"):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_missing_gemini_executable_is_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(LLMError, match="not found on PATH"):
        backend(tmp_path).complete("extract", "x", SCHEMA, "strong")


def test_build_adapters_selects_gemini_when_configured(tmp_path):
    gemini_adapters = build_adapters(Settings(llm=LlmSettings(provider="gemini")), tmp_path)
    assert isinstance(gemini_adapters.llm, GeminiCliBackend)
    assert isinstance(gemini_adapters.search_fallback, GeminiWebSearch)

    claude_adapters = build_adapters(Settings(llm=LlmSettings(provider="claude")), tmp_path)
    assert isinstance(claude_adapters.llm, ClaudeCliBackend)
    assert isinstance(claude_adapters.search_fallback, ClaudeWebSearch)
