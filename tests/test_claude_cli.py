"""Tests for runtime.claude_cli: the headless `claude -p` wrapper.

The run_claude tests use a fake `claude` script, so the real subprocess path
(argv, stdin, cwd, environment, exit codes, timeout) is exercised without
signing in.
"""
import json
import os
import stat
import sys
from pathlib import Path

import pytest

import asyncio

import pydantic

import runtime.claude_cli as claude_cli
from runtime.claude_cli import (
    DEFAULT_DENY_READ,
    ClaudeCLIError,
    ClaudeResult,
    build_command,
    parse_result,
    run_claude,
    run_claude_structured,
    sandbox_settings,
)


# ── build_command ────────────────────────────────────────────────────────────


def _flag_value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def test_build_command_applies_containment_flags(tmp_path):
    mcp = tmp_path / "mcp.json"
    cmd = build_command(model="haiku", tools=["Read", "Bash"], mcp_config_path=mcp)
    assert cmd[:2] == ["claude", "-p"]
    assert "--restricted" in cmd
    assert "--strict-mcp-config" in cmd
    assert "--no-session-persistence" in cmd
    assert _flag_value(cmd, "--mcp-config") == str(mcp)
    assert _flag_value(cmd, "--tools") == "Read,Bash"
    assert _flag_value(cmd, "--allowedTools") == "Read,Bash"
    assert _flag_value(cmd, "--model") == "haiku"
    assert _flag_value(cmd, "--output-format") == "json"


def test_build_command_passes_settings_path(tmp_path):
    settings = tmp_path / "settings.json"
    cmd = build_command(
        model="haiku", tools=["Bash"], mcp_config_path=tmp_path / "m.json", settings_path=settings
    )
    assert _flag_value(cmd, "--settings") == str(settings)
    assert "--settings" not in build_command(
        model="haiku", tools=["Bash"], mcp_config_path=tmp_path / "m.json"
    )


def test_sandbox_settings_lock_down_bash():
    sb = sandbox_settings()["sandbox"]
    assert sb["enabled"] is True
    assert sb["failIfUnavailable"] is True
    assert sb["allowUnsandboxedCommands"] is False
    assert sb["network"]["allowedDomains"] == []
    assert "~/.claude/.credentials.json" in sb["filesystem"]["denyRead"]
    assert sb["filesystem"]["denyRead"] == list(DEFAULT_DENY_READ)


def test_sandbox_settings_custom_lists():
    sb = sandbox_settings(deny_read=["/secret"], allowed_domains=["pypi.org"])["sandbox"]
    assert sb["filesystem"]["denyRead"] == ["/secret"]
    assert sb["network"]["allowedDomains"] == ["pypi.org"]


def test_build_command_no_tools_passes_empty_tools_and_no_allowlist(tmp_path):
    cmd = build_command(model="sonnet", tools=[], mcp_config_path=tmp_path / "m.json")
    assert _flag_value(cmd, "--tools") == ""
    assert "--allowedTools" not in cmd


def test_build_command_optional_system_prompt_and_schema(tmp_path):
    schema = {"type": "object"}
    cmd = build_command(
        model="sonnet",
        tools=["Read"],
        mcp_config_path=tmp_path / "m.json",
        system_prompt="Be terse.",
        json_schema=schema,
    )
    assert _flag_value(cmd, "--append-system-prompt") == "Be terse."
    assert json.loads(_flag_value(cmd, "--json-schema")) == schema
    plain = build_command(model="sonnet", tools=["Read"], mcp_config_path=tmp_path / "m.json")
    assert "--append-system-prompt" not in plain
    assert "--json-schema" not in plain


# ── parse_result ─────────────────────────────────────────────────────────────


def test_parse_result_text_and_structured():
    out = json.dumps({"result": "hi", "is_error": False, "structured_output": {"a": 1}})
    res = parse_result(out.encode())
    assert res.text == "hi"
    assert res.structured == {"a": 1}


@pytest.mark.parametrize(
    "stdout",
    [
        b"not json",
        b"[1, 2]",
        json.dumps({"result": "Not logged in", "is_error": True}).encode(),
        json.dumps({"is_error": False}).encode(),
    ],
)
def test_parse_result_rejects_bad_output(stdout):
    with pytest.raises(ClaudeCLIError):
        parse_result(stdout)


# ── run_claude with a fake binary ────────────────────────────────────────────

_FAKE = """#!{python}
import json, os, sys, time
mode = os.environ.get("FAKE_MODE", "ok")
record = {{
    "argv": sys.argv[1:],
    "stdin": sys.stdin.read(),
    "cwd": os.getcwd(),
    "has_api_key": "ANTHROPIC_API_KEY" in os.environ,
    "pid": os.getpid(),
    "pgrp": os.getpgrp(),
    "mcp": open(sys.argv[sys.argv.index("--mcp-config") + 1]).read(),
    "settings": open(sys.argv[sys.argv.index("--settings") + 1]).read(),
}}
open(os.environ["FAKE_RECORD"], "w").write(json.dumps(record))
if mode == "sleep":
    time.sleep(30)
if mode == "error":
    print(json.dumps({{"result": "Not logged in", "is_error": True}}))
    sys.exit(1)
if mode == "error_no_result":
    print(json.dumps({{"result": None, "is_error": True, "subtype": "error_during_execution"}}))
    sys.exit(0)
if mode == "crash":
    sys.stderr.write("segfault-ish")
    sys.exit(2)
if mode == "textjson":
    print(json.dumps({{"result": json.dumps({{"ok": True}}), "is_error": False}}))
    sys.exit(0)
print(json.dumps({{"result": "done", "is_error": False, "structured_output": {{"ok": True}}}}))
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    script = tmp_path / "bin" / "claude"
    script.parent.mkdir()
    script.write_text(_FAKE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    record = tmp_path / "record.json"
    monkeypatch.setenv("FAKE_RECORD", str(record))
    monkeypatch.setenv("AGENT_FACTORY_CLAUDE_BIN", str(script))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    return record


@pytest.mark.asyncio
async def test_run_claude_passes_prompt_on_stdin_in_cwd(fake_claude, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    res = await run_claude("Do the task", model="haiku", tools=["Read"], cwd=work)
    assert res.text == "done"
    assert res.structured == {"ok": True}

    rec = json.loads(fake_claude.read_text())
    assert rec["stdin"] == "Do the task"
    assert Path(rec["cwd"]) == work
    assert json.loads(rec["mcp"]) == {"mcpServers": {}}
    assert json.loads(rec["settings"]) == sandbox_settings()
    assert "Do the task" not in rec["argv"]


@pytest.mark.asyncio
async def test_run_claude_passes_custom_sandbox_lists(fake_claude, tmp_path):
    await run_claude(
        "x", model="haiku", tools=["Bash"], cwd=tmp_path,
        deny_read=["/secret"], allowed_domains=["pypi.org"],
    )
    rec = json.loads(fake_claude.read_text())
    assert json.loads(rec["settings"]) == sandbox_settings(["/secret"], ["pypi.org"])


@pytest.mark.asyncio
async def test_run_claude_strips_api_key(fake_claude, tmp_path):
    await run_claude("x", model="haiku", tools=[], cwd=tmp_path)
    assert json.loads(fake_claude.read_text())["has_api_key"] is False
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-should-not-leak"  # parent env untouched


@pytest.mark.asyncio
async def test_run_claude_error_result_raises_with_message(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "error")
    with pytest.raises(ClaudeCLIError, match="Not logged in"):
        await run_claude("x", model="haiku", tools=[], cwd=tmp_path)


@pytest.mark.asyncio
async def test_run_claude_error_without_result_names_subtype(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "error_no_result")
    with pytest.raises(ClaudeCLIError, match="error_during_execution"):
        await run_claude("x", model="haiku", tools=[], cwd=tmp_path)


@pytest.mark.asyncio
async def test_run_claude_child_has_its_own_process_group(fake_claude, tmp_path):
    """A terminal's Ctrl-C signals the foreground group; the claude run must not be in it."""
    await run_claude("x", model="haiku", tools=[], cwd=tmp_path)
    assert json.loads(fake_claude.read_text())["pgrp"] != os.getpgrp()


@pytest.mark.asyncio
async def test_run_claude_cancel_kills_child(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "sleep")
    task = asyncio.create_task(run_claude("x", model="haiku", tools=[], cwd=tmp_path))
    for _ in range(200):
        if fake_claude.exists():
            break
        await asyncio.sleep(0.05)
    pid = json.loads(fake_claude.read_text())["pid"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_run_claude_nonzero_exit_raises(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "crash")
    with pytest.raises(ClaudeCLIError, match="exited 2"):
        await run_claude("x", model="haiku", tools=[], cwd=tmp_path)


@pytest.mark.asyncio
async def test_run_claude_timeout_kills_process(fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "sleep")
    with pytest.raises(ClaudeCLIError, match="timed out"):
        await run_claude("x", model="haiku", tools=[], cwd=tmp_path, timeout=1)


@pytest.mark.asyncio
async def test_run_claude_missing_binary_raises(tmp_path):
    with pytest.raises(ClaudeCLIError, match="not found"):
        await run_claude(
            "x", model="haiku", tools=[], cwd=tmp_path, claude_bin=str(tmp_path / "nope")
        )



# ── run_claude_structured ────────────────────────────────────────────────────


class _Ok(pydantic.BaseModel):
    ok: bool


class _NeedsX(pydantic.BaseModel):
    x: int


@pytest.mark.asyncio
async def test_run_claude_structured_validates_and_isolates(fake_claude):
    res = await run_claude_structured("Answer", _Ok, model="sonnet", system_prompt="Be brief.")
    assert res == _Ok(ok=True)

    rec = json.loads(fake_claude.read_text())
    argv = rec["argv"]
    assert argv[argv.index("--tools") + 1] == ""  # no tools: answer only
    assert "--allowedTools" not in argv
    assert json.loads(argv[argv.index("--json-schema") + 1]) == _Ok.model_json_schema()
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert not Path(rec["cwd"]).exists()  # a throwaway directory, removed afterwards


@pytest.mark.asyncio
async def test_run_claude_structured_uses_given_cwd_and_tools(fake_claude, tmp_path):
    await run_claude_structured("Answer", _Ok, model="sonnet", tools=["Read"], cwd=tmp_path)
    rec = json.loads(fake_claude.read_text())
    assert Path(rec["cwd"]) == tmp_path
    assert rec["argv"][rec["argv"].index("--tools") + 1] == "Read"


@pytest.mark.asyncio
async def test_run_claude_structured_falls_back_to_text_json(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "textjson")
    assert await run_claude_structured("Answer", _Ok, model="haiku") == _Ok(ok=True)


@pytest.mark.asyncio
async def test_run_claude_structured_rejects_mismatched_output(fake_claude):
    with pytest.raises(ClaudeCLIError, match="_NeedsX"):
        await run_claude_structured("Answer", _NeedsX, model="haiku")


# ── concurrency cap ──────────────────────────────────────────────────────────


async def _peak_concurrency(monkeypatch, runs: int) -> int:
    active = peak = 0

    async def fake_unlimited(prompt, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return ClaudeResult(text="ok")

    monkeypatch.setattr(claude_cli, "_run_claude_unlimited", fake_unlimited)
    await asyncio.gather(
        *[run_claude("x", model="haiku", tools=[], cwd=Path(".")) for _ in range(runs)]
    )
    return peak


@pytest.mark.asyncio
async def test_run_claude_caps_concurrency_at_two_by_default(monkeypatch):
    monkeypatch.delenv("AGENT_FACTORY_MAX_CLAUDE", raising=False)
    assert await _peak_concurrency(monkeypatch, runs=5) == 2


@pytest.mark.asyncio
async def test_run_claude_concurrency_cap_from_env(monkeypatch):
    monkeypatch.setenv("AGENT_FACTORY_MAX_CLAUDE", "1")
    assert await _peak_concurrency(monkeypatch, runs=3) == 1
