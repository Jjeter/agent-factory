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

Runs share the owner's usage limits with interactive use, so at most
``AGENT_FACTORY_MAX_CLAUDE`` (default 2) run at once per event loop; others wait.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import pydantic

logger = logging.getLogger(__name__)

_ModelT = TypeVar("_ModelT", bound=pydantic.BaseModel)

_EMPTY_MCP_CONFIG = '{"mcpServers": {}}'
DEFAULT_TIMEOUT_SECONDS = 900.0
DEFAULT_MAX_CONCURRENT = 2

# One semaphore per event loop: asyncio primitives can't be shared across loops.
_run_limits: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


def _run_limit() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _run_limits.get(loop)
    if sem is None:
        limit = int(os.environ.get("AGENT_FACTORY_MAX_CLAUDE", DEFAULT_MAX_CONCURRENT))
        sem = asyncio.Semaphore(max(1, limit))
        _run_limits[loop] = sem
    return sem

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
        detail = data.get("result") or data.get("errors") or data.get("subtype") or "no details"
        raise ClaudeCLIError(f"claude returned an error: {str(detail)[:300]}")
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
    an error result. Waits for a free slot if AGENT_FACTORY_MAX_CLAUDE runs are active.
    """
    async with _run_limit():
        return await _run_claude_unlimited(
            prompt,
            model=model,
            tools=tools,
            cwd=cwd,
            system_prompt=system_prompt,
            json_schema=json_schema,
            timeout=timeout,
            claude_bin=claude_bin,
            deny_read=deny_read,
            allowed_domains=allowed_domains,
        )


async def _run_claude_unlimited(
    prompt: str,
    *,
    model: str,
    tools: list[str],
    cwd: Path,
    system_prompt: str,
    json_schema: dict | None,
    timeout: float,
    claude_bin: str | None,
    deny_read: list[str] | tuple[str, ...],
    allowed_domains: list[str] | tuple[str, ...],
) -> ClaudeResult:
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
                # Its own session, so a terminal's Ctrl-C (SIGINT to the whole foreground
                # group) doesn't kill the run that `run-agent`'s graceful stop waits for.
                start_new_session=True,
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
        except BaseException:
            # Cancelled (an aborted agent). In its own session the child would outlive us.
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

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


def structured_data(result: ClaudeResult) -> Any:
    """Return a run's structured output, falling back to parsing its text as JSON."""
    if result.structured is not None:
        return result.structured
    try:
        return json.loads(result.text)
    except json.JSONDecodeError as exc:
        raise ClaudeCLIError(f"output is not JSON: {result.text[:200]!r}") from exc


async def run_claude_structured(
    prompt: str,
    output_type: type[_ModelT],
    *,
    model: str,
    system_prompt: str = "",
    tools: list[str] | tuple[str, ...] = (),
    cwd: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> _ModelT:
    """Run `claude -p` with ``output_type``'s JSON schema and return a validated instance.

    With no ``tools`` (the default) the model can only answer. ``cwd`` defaults to a
    fresh empty directory, so no project files or CLAUDE.md are in reach.

    Raises ClaudeCLIError if the run fails or its output doesn't match ``output_type``.
    """
    async def _run(workdir: Path) -> ClaudeResult:
        return await run_claude(
            prompt,
            model=model,
            tools=list(tools),
            cwd=workdir,
            system_prompt=system_prompt,
            json_schema=output_type.model_json_schema(),
            timeout=timeout,
        )

    if cwd is None:
        with tempfile.TemporaryDirectory(prefix="agent-factory-cwd-") as tmp:
            result = await _run(Path(tmp))
    else:
        result = await _run(cwd)
    try:
        return output_type.model_validate(structured_data(result))
    except pydantic.ValidationError as exc:
        raise ClaudeCLIError(f"output doesn't match {output_type.__name__}: {exc}") from exc
