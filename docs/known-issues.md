# Known issues

Found during the 2026-12-02 cleanup and checked against the code at that time. Line numbers refer
to commit `21d2934`. Delete an entry when its fix lands.

## `agent-factory create` can't produce a cluster

`agent-factory demo` works because it calls `factory/generator.py` directly. The real path,
`create`, starts the factory cluster in a subprocess (`factory/runner.py`). That cluster can't get
from a goal to a cluster directory, for four separate reasons:

1. **Every factory task waits on a reviewer that never runs.** `FactoryBossAgent.decompose_goal`
   gives each task one pending review from `factory-critic-01` (`factory/boss.py:145`), but
   `run_factory` starts only the boss, researcher, security-checker and executor. The boss promotes
   a task only when all its reviews are approved (`runtime/boss.py`, `_evaluate_reviews`), so each
   task sits in `peer_review` forever. Stuck detection doesn't catch it either: it only looks at
   `in-progress` tasks (`runtime/boss.py:122`).
2. **The factory workers' prompts are never used.** `FactoryResearcherAgent` and the others set a
   `SYSTEM_PROMPT` class attribute (`factory/workers.py`), but `WorkerAgent._execute_task` reads
   `self._config.system_prompt` (`runtime/worker.py:221`), and `run_factory` leaves that empty. All
   three workers run under the generic "You are a helpful AI assistant" prompt.
3. **The executor can't write files.** Its tasks say to call `generator.render_*()` and write files
   atomically, but workers make one `messages.create` call with no tools and store the text reply
   as a document. Nothing in the `create` path calls the generator or writes into the cluster
   directory, which `create` makes empty.
4. **The security checker has nothing to do.** It claims tasks whose `assigned_role` is
   `security-checker`, and none of the seven `_FACTORY_TASKS` have that role. It idles.

The handoff's step 1 (`docs/HANDOFF-2026-12-02.md`, a headless Claude Code process per worker)
fixes the third issue and is the natural place to fix the second. The first and fourth are
wiring: start a critic in `run_factory`, or drop the reviewer, and either give the security
checker a task or stop starting it.

## The tool allowlist check can never fire

`runtime/worker.py:225-239` blocks `tool_use` blocks whose tool isn't in the role's
`tool_allowlist`. The same call passes no `tools`, so the API never returns a `tool_use` block, and
the generated allowlists have no effect. `tests/test_security.py` passes only because it feeds a
mocked `tool_use` response. Fix this with the handoff's step 1, by passing `tool_allowlist` to
`--allowedTools`.

## Weak test assertions

Each of these passes whatever the command prints:

- `test_status_in_progress` (`tests/test_factory_cli.py`) asserts
  `"IN PROGRESS" in output or exit_code == 0`.
- `test_status_complete` only checks the exit code, against a cluster that doesn't exist, so it
  never sees a completed status.
- `test_logs_tail` asserts at most three non-separator lines, so empty output passes.
