"""Run one agent step as a headless Claude Code process (`claude -p`).

Each call starts the unmodified `claude` binary, which signs in with the owner's
own Claude subscription. Containment flags, applied to every call:

- ``--restricted``: ignores user, project and local settings files (the owner's
  permission mode, hooks and CLAUDE.md don't reach agents), confines the file
  tools to the working directory, and drops Bash unless ``tools`` names it.
- ``--tools`` and ``--allowedTools`` set to the same list: only those built-in
  tools exist, and they run without a permission prompt.
- ``--strict-mcp-config`` with an empty ``--mcp-config``: no MCP servers, so no
  claude.ai connectors. ``--tools`` alone doesn't block them; see
  ``scripts/probe-mcp-containment.sh``.
- ``--settings`` with Claude Code's sandbox enabled for Bash: writes only in the
  working directory, no network, no reading the paths in ``DEFAULT_DENY_READ``,
  and no unsandboxed escape hatch. ``--restricted`` skips the owner's own sandbox
  settings, so without this a worker's Bash runs with the owner's full
  permissions; see ``scripts/probe_bash_sandbox.py``. ``failIfUnavailable`` makes
  a run fail rather than run Bash unsandboxed where the sandbox can't start.

``ANTHROPIC_API_KEY`` is removed from the child's environment so the process
uses the subscription login instead of billing an API key.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_EMPTY_MCP_CONFIG = '{"mcpServers": {}}'
DEFAULT_TIMEOUT_SECONDS = 900.0

# Credential locations a worker's Bash may not read (the sandbox allows other reads).
DEFAULT_DENY_READ: tuple[str, ...] = (
    "~/.claude/.credentials.json",
    "~/.ssh",
    "~/.aws",
    "~/.config/gh",
    "~/.netrc",
    "~/.gnupg",
)


def sandbox_settings(
    deny_read: list[str] | tuple[str, ...] = DEFAULT_DENY_READ,
    allowed_domains: list[str] | tuple[str, ...] = (),
) -> dict:
    """Return the ``--settings`` object that sandboxes a run's Bash commands."""
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": list(allowed_domains)},
            "filesystem": {"denyRead": list(deny_read)},
        }
    }


class ClaudeCLIError(RuntimeError):
    """The `claude` process failed, timed out, or returned an error result."""


@dataclass
class ClaudeResult:
    """Parsed `--output-format json` result of one `claude -p` run."""

    text: str
    structured: Any = None
    raw: dict = field(default_factory=dict)


def build_command(
    *,
    model: str,
    tools: list[str],
    mcp_config_path: Path,
    settings_path: Path | None = None,
    system_prompt: str = "",
    json_schema: dict | None = None,
    claude_bin: str = "claude",
) -> list[str]:
    """Return the argv for one headless run. The prompt goes on stdin."""
    tool_list = ",".join(tools)
    cmd = [
        claude_bin,
        "-p",
        "--output-format", "json",
        "--model", model,
        "--restricted",
        "--tools", tool_list,
        "--strict-mcp-config",
        "--mcp-config", str(mcp_config_path),
        "--no-session-persistence",
    ]
    if tools:
        cmd += ["--allowedTools", tool_list]
    if settings_path is not None:
        cmd += ["--settings", str(settings_path)]
    if system_prompt:
        cmd += ["--append-system-prompt", system_prompt]
    if json_schema is not None:
        cmd += ["--json-schema", json.dumps(json_schema)]
    return cmd


def parse_result(stdout: bytes) -> ClaudeResult:
    """Parse the final JSON object `claude -p --output-format json` prints."""
    try:
        data = json.loads(stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise ClaudeCLIError(f"claude printed non-JSON output: {stdout[:300]!r}") from exc
    if not isinstance(data, dict):
        raise ClaudeCLIError(f"claude printed unexpected JSON: {str(data)[:300]}")
    if data.get("is_error"):
        raise ClaudeCLIError(f"claude returned an error: {str(data.get('result'))[:300]}")
    text = data.get("result")
    if not isinstance(text, str):
        raise ClaudeCLIError("claude result has no text")
    return ClaudeResult(text=text, structured=data.get("structured_output"), raw=data)


async def run_claude(
    prompt: str,
    *,
    model: str,
    tools: list[str],
    cwd: Path,
    system_prompt: str = "",
    json_schema: dict | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    claude_bin: str | None = None,
    deny_read: list[str] | tuple[str, ...] = DEFAULT_DENY_READ,
    allowed_domains: list[str] | tuple[str, ...] = (),
) -> ClaudeResult:
    """Run `claude -p` in ``cwd`` with ``prompt`` on stdin and return its result.

    Bash runs sandboxed (see the module docstring): ``deny_read`` lists paths it may
    not read and ``allowed_domains`` the only hosts it may reach (none by default).

    Raises ClaudeCLIError on a non-zero exit, a timeout, unparseable output, or
    an error result.
    """
    claude_bin = claude_bin or os.environ.get("AGENT_FACTORY_CLAUDE_BIN", "claude")
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}

    with tempfile.TemporaryDirectory(prefix="agent-factory-") as tmp:
        mcp_config_path = Path(tmp) / "mcp.json"
        mcp_config_path.write_text(_EMPTY_MCP_CONFIG, encoding="utf-8")
        settings_path = Path(tmp) / "settings.json"
        settings_path.write_text(
            json.dumps(sandbox_settings(deny_read, allowed_domains)), encoding="utf-8"
        )
        cmd = build_command(
            model=model,
            tools=tools,
            mcp_config_path=mcp_config_path,
            settings_path=settings_path,
            system_prompt=system_prompt,
            json_schema=json_schema,
            claude_bin=claude_bin,
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise ClaudeCLIError(f"claude binary not found: {claude_bin}") from exc

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(prompt.encode("utf-8")), timeout=timeout
            )
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ClaudeCLIError(f"claude timed out after {timeout:.0f}s") from exc

    if proc.returncode != 0:
        # An error result still prints JSON on stdout; prefer its message.
        try:
            parse_result(stdout)
        except ClaudeCLIError as exc:
            raise ClaudeCLIError(
                f"claude exited {proc.returncode}: {exc}; stderr: {stderr[-300:]!r}"
            ) from exc
        raise ClaudeCLIError(f"claude exited {proc.returncode}; stderr: {stderr[-300:]!r}")
    return parse_result(stdout)
