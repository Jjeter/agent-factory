"""Live checks of runtime.claude_cli against the real `claude` binary.

Skipped unless AGENT_FACTORY_LIVE=1. They sign in with your Claude subscription and
spend a little of its usage (three short Haiku runs). Run from a normal terminal, not a
sandboxed Claude Code Bash tool (it can't read the login):

    AGENT_FACTORY_LIVE=1 .venv/bin/python -m pytest tests/test_claude_cli_live.py -v --no-cov

They check what the unit tests can only assume: that `--restricted` keeps the login
working, that the prompt arrives on stdin, that `--json-schema` output lands in
`structured_output`, and that file tools can't read outside the working directory.
"""
import os
import uuid

import pytest

from runtime.claude_cli import run_claude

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
