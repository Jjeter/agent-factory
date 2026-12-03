# Known issues

Found during the 2026-12-02 cleanup and review, and checked against the code at that time. Line
numbers refer to commit `cf9a4be` (the code under `runtime/` and `factory/` is unchanged since
`21d2934`). Delete an entry when its fix lands.

No path through v0.1.0 takes a goal to an approved task. `create` stops at the first factory
task, `demo` waits forever, and a generated cluster's containers exit as soon as they start. The
151 passing tests don't catch this because they mock the LLM and test each piece on its own.

## `agent-factory create` can't produce a cluster

`create` starts the factory cluster in a subprocess (`factory/runner.py`). That cluster can't get
from a goal to a cluster directory, for four separate reasons:

1. **Every factory task waits on a reviewer that never runs.** `FactoryBossAgent.decompose_goal`
   gives each task one pending review from `factory-critic-01` (`factory/boss.py:145`), but
   `run_factory` starts only the boss, researcher, security-checker and executor. The boss promotes
   a task only when all its reviews are approved (`runtime/boss.py`, `_evaluate_reviews`), so each
   task sits in `peer_review` forever. Stuck detection doesn't catch it either: it only looks at
   `in-progress` tasks (`runtime/boss.py:122`).
2. **The factory workers' prompts are never used.** `FactoryResearcherAgent` and the others set a
   `SYSTEM_PROMPT` class attribute (`factory/workers.py`), but `WorkerAgent._execute_task` reads
   `self._config.system_prompt` (`runtime/worker.py`, `_execute_task`), and `run_factory` leaves
   that empty. All three workers run under the generic "You are a helpful AI assistant" prompt.
3. **The executor doesn't write the cluster.** Its tasks say to call `generator.render_*()` and
   write files atomically. Workers now run `claude -p` with file tools, but only inside their
   `workspace_dir` (default `workspace/` under the process's working directory), and nothing points
   the executor at the cluster directory or the generator. Nothing in the `create` path writes into
   the cluster directory, which `create` makes empty.
4. **The security checker has nothing to do.** It claims tasks whose `assigned_role` is
   `security-checker`, and none of the seven `_FACTORY_TASKS` have that role. It idles.

Workers now run a headless Claude Code process (the handoff's step 1), which gives the executor
the tools the third issue needs but not the wiring. The second is a one-line fix in `run_factory`
or the worker classes. The first and fourth are
wiring: start a critic in `run_factory`, or drop the reviewer, and either give the security
checker a task or stop starting it.

A simpler fix for all four: the factory's steps are fixed, and `factory/pipeline.py` plus
`factory/generator.py` already do the work. `create` could call them directly in one process
instead of running them as a heartbeat cluster.

## `agent-factory demo` never finishes

An earlier version of this file said `demo` works because it calls the generator directly. It
doesn't. `_do_demo_setup` (`runtime/cli.py:430`) inserts the demo goal into
`~/.agent-factory/factory.db` and starts `factory.runner`, the same factory cluster `create` uses,
so it hits every problem in the section above. Then `_poll_demo_until_approved` (`runtime/cli.py:467`)
waits for an approved task in `clusters/demo-date-arithmetic/db/cluster.db`. Nothing writes tasks
to that file: the committed copy has no goals and no tasks. The loop never exits.

Nothing starts the demo cluster's own boss and coder either, so the walkthrough the README used to
describe (the boss decomposing the goal, the coder executing tasks) can't happen.

## Generated clusters exit on startup

Every generated `docker-compose.yml` and `Dockerfile` runs `python -m runtime.cli run-agent`
(`factory/generator.py:62,70,79,146,158`; the committed demo cluster has the same commands). There
is no `run-agent` command, and `runtime/cli.py` has no `if __name__ == "__main__":` block, so
`python -m runtime.cli` imports the module and exits 0 without doing anything. Running
`python -m runtime.cli run-agent --role boss` confirms it. Every container stops immediately and
`docker compose up -d` still reports success.

Fixing this needs a `run-agent` command that loads `config/cluster.yaml` and the role's YAML,
builds a `BossAgent` or `WorkerAgent`, and runs it, plus a `__main__` block or an entry point the
containers can call.

## The CI smoke test can't fail

`.github/workflows/smoke-test.yml` starts the demo cluster, waits 15 seconds, and checks that
`clusters/demo-date-arithmetic/db/cluster.db` has at least two `agent_status` rows. That file is
the committed seed database, which has held two rows (`boss-01`, `coder-01`) since `268e40a`. The
containers mount a named volume at `/data` (`db_path: /data/cluster.db`) and never touch the file
on the host. The check passes whether the containers run, crash, or exit at once, and given the
section above, they exit at once.

A test that means something has to read the database the agents write to (for example,
`docker compose exec` into a running service, or a bind mount) and check that something changed
after startup, such as a fresh `last_heartbeat`.

## The boss assigns tasks to roles that may not exist

`BossAgent._decompose_goal` (`runtime/boss.py:510`) sends the LLM only the goal text, not the
cluster's roles. The model picks `assigned_role` and `reviewer_roles` freely. Then:

- A task assigned to a role with no worker is never claimed and stays in `todo`.
- `_resolve_reviewer_agents` skips reviewer roles that have no agent. If it skips all of them, the
  task gets no `task_reviews` rows, `_evaluate_reviews` returns `"pending"` for good, and the task
  stays in `peer_review`.
- The prompt asks for at least two reviewer roles other than the worker's. The demo cluster has
  only `coder` and `critic`, so that can't be met.

`_resolve_reviewer_agents` also reads `agent_status`, which is filled in only after each agent's
first heartbeat. A goal set before the workers have started gets no reviewers. And it maps each role
to one agent, so running several agents of the same role spreads claiming but not reviews.

Fix: pass the cluster's role list into the decomposition prompt, constrain `assigned_role` and
`reviewer_roles` to it, and resolve reviewers from the cluster config instead of `agent_status`.

## Rejections never escalate the model, and nothing caps retries

REQUIREMENTS §3 says a task moves up a model tier after two peer rejections. That was never built.
`_reject_back_to_in_progress` (`runtime/boss.py:463`) increments `escalation_count` but leaves
`model_tier` alone. The tier changes only in `_detect_stuck_tasks`, after 30 minutes in
`in-progress`, and a rejected task is picked up again on the worker's next heartbeat, so it never
counts as stuck.

Nothing limits how many times a task can be rejected and redone either. A strict reviewer and a
weak worker can loop on one task for as long as the cluster runs, with an LLM call on each pass.

Fix: in `_reject_back_to_in_progress`, raise the tier when `escalation_count` reaches the
threshold, and after a maximum number of rejections stop retrying and escalate to the user.

## `jitter_seconds` is ignored

`AgentConfig.jitter_seconds` and the generated `cluster.yaml` set the jitter, but
`BaseAgent.start` hardcodes it (`runtime/heartbeat.py:47`: `random.uniform(-30, 30)`). With the
production interval of 600 seconds that's harmless. With short intervals it isn't: ±30 seconds
swamps the demo cluster's 1.25 and 2.5 second stagger offsets, and with an interval under 30 seconds
the sleep is often clamped to 0, so the agent ticks back to back.

## `TaskStateMachine` isn't used by the agents

`runtime/state_machine.py` defines the allowed transitions, and Phase 1 planned for every status
change to go through `TaskStateMachine.apply()`. Only `cluster approve` (`runtime/cli.py:716`) does.
`runtime/boss.py:27` imports the class without using it, and the boss and workers change `status`
with plain `UPDATE` statements. An invalid transition from an agent would go through unchecked.

## The wheel installs top-level `runtime` and `factory` packages

`pyproject.toml:37` packages `runtime` and `factory` as top-level modules. Both names are generic,
and installing `agent-cluster-factory` next to any other distribution that ships a `runtime` or
`factory` module makes one overwrite the other. Moving both under one package (for example
`agent_factory.runtime` and `agent_factory.factory`) fixes it. This changes every import and the
entry points in `pyproject.toml`, and generated clusters copy `runtime/` by path, so the generator
needs updating too.

## The boss and the factory pipeline still call the API

Workers run `claude -p` on the owner's subscription login (`runtime/claude_cli.py`), but
`BossAgent` (`runtime/boss.py`) and `factory/pipeline.py` still call `AsyncAnthropic` and need
`ANTHROPIC_API_KEY`. Until they move to `run_claude` too, a cluster can't run on a subscription
alone.

## Worker Bash isn't sandboxed

`claude_tools` defaults to Read, Write, Edit, Glob, Grep and Bash. `--restricted` confines the file
tools to the worker's `workspace_dir`, but not Bash, and because `--restricted` ignores user,
project and local settings files, Claude Code's sandbox settings don't apply either. A worker's
Bash commands run with the owner's full permissions. `--settings` still applies under
`--restricted`, so passing sandbox settings that way may fix it; check with a probe like
`scripts/probe-mcp-containment.sh` before relying on it. Until then, drop Bash from `claude_tools`
for roles that don't need to run code.

## Weak test assertions

Each of these passes whatever the command prints:

- `test_status_in_progress` (`tests/test_factory_cli.py`) asserts
  `"IN PROGRESS" in output or exit_code == 0`.
- `test_status_complete` only checks the exit code, against a cluster that doesn't exist, so it
  never sees a completed status.
- `test_logs_tail` asserts at most three non-separator lines, so empty output passes.
