# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

### Changed

- **Workers run headless Claude Code.** `WorkerAgent` runs each task and each peer review as a
  `claude -p` process (`runtime/claude_cli.py`) on the owner's subscription login, instead of one
  text-only API call. Every run gets `--restricted`, `--strict-mcp-config` with an empty MCP
  config, and `--tools`/`--allowedTools` from the new `claude_tools` config field, and runs in the
  new `workspace_dir`. `ANTHROPIC_API_KEY` is removed from the child's environment. Workers must
  end their output with an Evidence section, and reviewers (read-only tools, JSON-schema output)
  judge it. `model_tier` maps to the `haiku`/`sonnet`/`opus` aliases.
- **Worker Bash is sandboxed.** Every `claude -p` run also gets `--settings` enabling Claude Code's
  sandbox: Bash writes only in the working directory, has no network, can't read common credential
  paths (`DEFAULT_DENY_READ`, including `~/.claude/.credentials.json`), and has no unsandboxed
  escape hatch. Where the sandbox can't start, the run fails instead of running Bash unsandboxed.
  `scripts/probe_bash_sandbox.py` showed that without it, worker Bash could write outside the
  workspace, read other files and reach the network.

- **The boss and the factory pipeline run headless Claude Code too.** `BossAgent`'s
  decomposition, goal-completion and unblocking-hint calls, `factory/pipeline.py` and
  `agent-factory add-role` use `run_claude_structured`: a `claude -p` run with no tools, a
  throwaway working directory and the output model's JSON schema. Nothing calls the Anthropic
  API directly any more; the `anthropic` dependency is gone. The pipeline functions no longer take
  an `llm` argument.
- **At most two `claude` processes at once.** `run_claude` waits for a slot when
  `AGENT_FACTORY_MAX_CLAUDE` (default 2) runs are active in the event loop, since runs share the
  owner's usage limits.

### Removed

- The `tool_use` allowlist check in `WorkerAgent._execute_task`, which could never fire.
  `tool_allowlist` keeps its actual meaning: Python packages for the generated `requirements.txt`.

## [0.1.0] - 2026-03-10

### Added

- **Factory cluster**: `agent-factory create "<goal>"` generates a fully self-contained AI agent
  cluster artifact (docker-compose.yml, config YAML, runtime copy, seeded database, launch.sh)
  from a natural-language goal description.

- **Boss/worker heartbeat loop**: Generic async `BaseAgent` with configurable interval, jitter,
  and stagger offsets. `BossAgent` coordinates task lifecycle: decomposes goals into tasks,
  promotes tasks through peer review, escalates stuck tasks, detects AWOL agents, and fills
  gaps when no work is in flight. `WorkerAgent` executes tasks with role-based system prompts,
  submits outputs for peer review, and performs substantive peer reviews.

- **Task state machine**: Strict five-state machine (todo -> in-progress -> peer_review -> review
  -> approved) with typed `InvalidTransitionError`. Only the boss may promote to review; only the
  user may approve.

- **Model tier escalation**: Tasks escalate from haiku -> sonnet -> opus automatically after
  repeated peer review rejections.

- **Demo cluster**: Pre-built `clusters/demo-date-arithmetic/` artifact demonstrating a
  date arithmetic Python utility library cluster, ready to run with `./launch.sh`.

- **CLI**: `agent-factory` commands (create, list, status, approve, logs, demo) and
  `cluster` commands (goal set, tasks list, agents status, approve, logs).

- **Security hardening**: Tool allowlist enforcement (WorkerAgent rejects disallowed LLM tool
  calls), cross-cluster database isolation (path-based SQLite), AWOL agent detection with
  `activity_log` entries, and crash recovery (agent resumes prior in-progress task on restart).

- **CI**: GitHub Actions smoke test (Docker Compose cluster startup), secrets scan
  (truffleHog on every push and PR), and PyPI publish pipeline (TestPyPI gate -> PyPI ->
  GitHub Release) triggered on `v*` tag push with OIDC trusted publishing.
