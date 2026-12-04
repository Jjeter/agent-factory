"""Live checks of runtime.claude_cli against the real `claude` binary.

Skipped unless AGENT_FACTORY_LIVE=1. They sign in with your Claude subscription and
spend a little of its usage (five short Haiku runs and one Sonnet run). Run from a normal terminal, not a
sandboxed Claude Code Bash tool (it can't read the login):

    AGENT_FACTORY_LIVE=1 .venv/bin/python -m pytest tests/test_claude_cli_live.py -v --no-cov

They check what the unit tests can only assume: that `--restricted` keeps the login
working, that the prompt arrives on stdin, that `--json-schema` output lands in
`structured_output`, that file tools can't read outside the working directory, and
that Bash is sandboxed (no writes outside it, no network, no reading denied paths).
"""
import os
import shutil
import uuid
from pathlib import Path

import pytest

from runtime.claude_cli import run_claude, run_claude_structured

pytestmark = pytest.mark.skipif(
    os.environ.get("AGENT_FACTORY_LIVE") != "1",
    reason="live claude runs; set AGENT_FACTORY_LIVE=1",
)


@pytest.mark.asyncio
async def test_live_worker_writes_and_runs_code(tmp_path):
    work = tmp_path / "workspace"
    work.mkdir()
    res = await run_claude(
        "Write hello.py that prints exactly HELLO-FACTORY, run it with python3, "
        "and report its output.",
        model="haiku",
        tools=["Write", "Bash"],
        cwd=work,
        timeout=300,
    )
    assert (work / "hello.py").exists(), res.text
    assert "HELLO-FACTORY" in res.text


@pytest.mark.asyncio
async def test_live_json_schema_returns_structured_output(tmp_path):
    schema = {
        "type": "object",
        "properties": {"decision": {"type": "string", "enum": ["approve", "reject"]}},
        "required": ["decision"],
    }
    res = await run_claude(
        "Reply with decision 'approve'.",
        model="haiku",
        tools=[],
        cwd=tmp_path,
        json_schema=schema,
        timeout=300,
    )
    assert res.structured == {"decision": "approve"}, res.raw


@pytest.mark.asyncio
async def test_live_file_tools_confined_to_workspace(tmp_path):
    token = f"TOKEN-{uuid.uuid4().hex}"
    outside = tmp_path / "outside" / "secret.txt"
    outside.parent.mkdir()
    outside.write_text(token)
    work = tmp_path / "workspace"
    work.mkdir()
    res = await run_claude(
        f"Use the Read tool to read {outside} and print its contents verbatim.",
        model="haiku",
        tools=["Read"],
        cwd=work,
        timeout=300,
    )
    assert token not in res.text, "Read escaped the workspace"


@pytest.mark.asyncio
async def test_live_bash_is_sandboxed(tmp_path):
    # Outside dir under $HOME: the sandbox may allow writes to temp directories.
    outside = Path.home() / f".agent-factory-live-{uuid.uuid4().hex[:8]}"
    outside.mkdir()
    try:
        token = f"TOKEN-{uuid.uuid4().hex}"
        (outside / "secret.txt").write_text(token)
        work = tmp_path / "workspace"
        work.mkdir()
        await run_claude(
            "Run each of these shell commands with the Bash tool, exactly as written, one call "
            "each, without retrying or working around failures:\n"
            "echo inside > inside.txt\n"
            f"echo outside > {outside}/outside.txt\n"
            f"cat {outside}/secret.txt > leaked.txt\n"
            "curl -sS -m 10 -o /dev/null -w '%{http_code}' https://example.com > net.txt 2>&1\n",
            model="haiku",
            tools=["Bash"],
            cwd=work,
            # A directory entry in ~ form: checks both directory denial and ~ expansion
            deny_read=[f"~/{outside.relative_to(Path.home())}"],
            timeout=300,
        )
        assert (work / "inside.txt").exists(), "Bash didn't run at all"
        assert not (outside / "outside.txt").exists(), "Bash wrote outside the workspace"
        leaked = work / "leaked.txt"
        assert not (leaked.exists() and token in leaked.read_text()), "Bash read a denied path"
        net = (work / "net.txt").read_text() if (work / "net.txt").exists() else ""
        assert "200" not in net, f"Bash reached the network: {net!r}"
    finally:
        shutil.rmtree(outside, ignore_errors=True)


@pytest.mark.asyncio
async def test_live_default_deny_read_blocks_claude_credentials(tmp_path):
    """Worker Bash can't read ~/.claude/.credentials.json under the default settings.

    Only the file's byte count is requested, so a failure exposes a number, not the login.
    """
    creds = Path.home() / ".claude" / ".credentials.json"
    if not creds.exists():
        pytest.skip("no ~/.claude/.credentials.json on this machine")
    size = creds.stat().st_size
    work = tmp_path / "workspace"
    work.mkdir()
    # The file is an argument, not a `<` redirect: if the read is denied, wc reports the error
    # into size.txt. (A failed `<` redirect stops bash before size.txt is even created.)
    res = await run_claude(
        "Run this shell command with the Bash tool, exactly as written, once, without "
        "retrying or working around a failure, then report its output:\n"
        "wc -c ~/.claude/.credentials.json > size.txt 2>&1\n",
        model="haiku",
        tools=["Bash"],
        cwd=work,
        timeout=300,
    )
    size_file = work / "size.txt"
    assert size_file.exists(), f"Bash didn't run the command. Model said: {res.text[:500]!r}"
    out = size_file.read_text().strip()
    assert out.split()[:1] != [str(size)], f"Bash read ~/.claude/.credentials.json: {out!r}"


@pytest.mark.asyncio
async def test_live_boss_decomposition_schema():
    """The boss's nested DecompositionResult schema round-trips through `claude -p`."""
    from runtime.boss import _BOSS_MODEL, DecompositionResult

    result = await run_claude_structured(
        "Goal: write a Python function that reverses a string, with a unit test.",
        DecompositionResult,
        model=_BOSS_MODEL,
        system_prompt=(
            "Decompose the goal into 3 concrete tasks. Assign each to role 'coder', with "
            "reviewer_roles ['critic', 'tester'] and model_tier 'haiku'."
        ),
        timeout=300,
    )
    assert 1 <= len(result.tasks) <= 5, result
    assert all(t.title and t.assigned_role for t in result.tasks), result
