# Known issues

Found during the 2026-12-02 cleanup and review, and checked against the code at that time. Line
numbers refer to commit `cf9a4be` (the code under `runtime/` and `factory/` is unchanged since
`21d2934`). Delete an entry when its fix lands.

`create` stops at the first factory task, `demo` waits forever, and a generated cluster's
containers have no `claude` to run their agents. One goal has run end to end on the host
(2026-12-04, the demo cluster with `cluster run-agent`), but only after its task order was fixed
by hand, and the boss judged it complete from task titles alone (see the boss entries below). The passing tests don't catch this because they mock the LLM and test each piece on its
own.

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

`demo` also doesn't start the demo cluster's own boss and coder. `cluster run-agent` can start them
by hand on the host (README, "Running a cluster by hand").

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

## Task priority has no defined direction, and tasks have no order

Workers claim the highest `priority` first (`runtime/worker.py`, `ORDER BY priority DESC`), but the
decomposition prompt never says which way priority runs, and tasks have no dependencies. In the
first host run (2026-12-04, demo cluster, a `days_between` goal), Sonnet numbered the tasks as
steps: implement = 1, write tests = 2, run tests = 3, critic review = 4. Workers would have done
them in reverse, and the critic would have reviewed code that didn't exist yet. The same run also
produced a "run the tests" task and a critic task that only repeat the Evidence section and the peer
review. It assigned reviewers to a `tester` role the cluster doesn't have.

Fix: tell the boss that higher priority runs first (or add a `depends_on` column that workers
respect), and that peer review and evidence are built in, so it shouldn't create tasks for them.

## Gap fill re-decomposes the whole goal

Every third tick, `BossAgent._gap_fill_and_completion_check` (`runtime/boss.py`) asks Sonnet
whether the goal is done. It sends only the approved tasks' titles and the first 100 characters of
their descriptions: no evidence, no output, no file contents. If the answer is no and no work is
active, "gap fill" calls `decompose_goal` with the goal text alone. That doesn't fill gaps. It
starts over and recreates tasks that are already approved.

In the first host run (2026-12-04), two approved tasks (implement `days_between`, write its tests)
were judged incomplete. The logged reason: the goal asks for the tests to be run and for a critic
review, "neither step appears in the completed tasks, and nothing shows the tests passing". Both had
happened: the coder's Evidence sections showed the tests passing, and the critic had approved both
tasks in peer review. The check sees neither. (The run had deleted the boss's separate "run the
tests" and "critic review" tasks by hand, which is why no task title mentioned them.) The boss then
created four new tasks, including copies of both approved ones. Nothing stops this repeating, since the next check sees the same kind of summaries. The
check's `reason` was thrown away until this was found; it's now logged. Once the copies of "run
the tests" and "critic review" were approved, the check passed, and said why it shouldn't be
trusted: "I haven't seen the test output or the files, so this rests on the task list."

Fix: pass the approved tasks' results (their documents) to the completion check, and give gap fill
the goal, the completed work and the check's reason, so it only asks for what's missing. Cap the
number of gap-fill rounds per goal.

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

## Generated clusters still assume Docker and an API key

Agents now run the host's `claude` CLI on the owner's login (`runtime/claude_cli.py`), but
`factory/generator.py` still writes clusters for Docker: containers that would run the agents,
a `requirements.txt` with `anthropic`, and a `launch.sh` that refuses to start without
`ANTHROPIC_API_KEY`. Containers have no `claude` binary or login, and mounting Claude
credentials into them is ruled out (`docs/HANDOFF-2026-12-02.md`). The containers' command,
`python -m runtime.cli run-agent --role <role>`, now exists, but it hasn't been tried inside a
container, and an agent there would fail on its first `claude` call anyway.

Agents should run on the host with `cluster run-agent`. The generator, `launch.sh` and the demo
cluster need reworking to match. The demo's `config/cluster.yaml` sets `db_path: /data/cluster.db`
(a container path), so on the host pass `--db-path`.

## Workers have no network, and roles can't change that

Worker Bash runs in Claude Code's sandbox with no allowed network domains
(`runtime/claude_cli.py`, `sandbox_settings`), so a worker can't `pip install` or fetch anything.
`run_claude` takes `allowed_domains`, but `WorkerAgent` doesn't pass it and `AgentConfig` has no
field for it. Add one when a role needs network access.

## Weak test assertions

Each of these passes whatever the command prints:

- `test_status_in_progress` (`tests/test_factory_cli.py`) asserts
  `"IN PROGRESS" in output or exit_code == 0`.
- `test_status_complete` only checks the exit code, against a cluster that doesn't exist, so it
  never sees a completed status.
- `test_logs_tail` asserts at most three non-separator lines, so empty output passes.
