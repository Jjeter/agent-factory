# Agent Factory

## What it is

Agent Factory is a Python system meant to take a natural-language goal and generate a
self-contained AI agent cluster for it. Each cluster gets its own boss, worker agents, peer review
pipeline, SQLite database and Docker Compose environment. The factory is itself built as an agent
cluster that decomposes the goal into agent roles and writes out a project directory.

## Status

**v0.1.0 doesn't work end to end without help.** One goal has run from start to finish on the host
with `cluster run-agent` (see "Running a cluster by hand"), but only after its task order was fixed
by hand; the boss's planning is the weak part. The commands meant to do it for you don't work:

- `agent-factory create` starts the factory cluster, which stalls on its first task.
- `agent-factory demo` waits forever for a task that nothing creates.
- Generated clusters, including the committed `clusters/demo-date-arithmetic/`, still target
  Docker containers that have no `claude` CLI. Their agents can run on the host with
  `cluster run-agent` instead.

Every LLM call (worker tasks and reviews, the boss, the factory pipeline) now runs as a headless
Claude Code process (`claude -p`) on your own Claude login, with no API key. Workers get file tools
and a sandboxed Bash in a workspace directory. `docs/known-issues.md` has the details and line references, and
`docs/HANDOFF-2026-12-02.md` has the plan for picking the project back up.

## Development

Requires Python 3.12+.

```bash
pip install -e '.[dev]'
pytest
```

The tests mock all LLM calls. The agents run the `claude` CLI, so it must be installed and signed
in; `AGENT_FACTORY_MAX_CLAUDE` (default 2) caps how many `claude` processes run at once.
`AGENT_FACTORY_LIVE=1 pytest tests/test_claude_cli_live.py --no-cov` checks the real CLI.

The pieces that do work on their own:

- `cluster db up` / `cluster db reset` create or reset a cluster database.
- `cluster goal set`, `cluster tasks list`, `cluster agents status` and `cluster approve` operate
  on a cluster database (`--db-path` or `CLUSTER_DB_PATH`). `goal set` calls the boss to
  decompose the goal, so it needs a signed-in `claude` CLI.
- `cluster run-agent --role <role>` runs one agent of a cluster on this machine: the boss for
  `--role boss`, a worker otherwise. It reads `config/cluster.yaml` and `config/agents/<role>.yaml`
  under `--cluster-dir`, and resolves relative paths against that directory. `--once` runs a
  single heartbeat tick. Ctrl-C stops after the current tick, and a second Ctrl-C aborts.
- `agent-factory list` and `status` show factory jobs from `~/.agent-factory/factory.db` (or
  `FACTORY_HOME`). `agent-factory approve` and `logs` read cluster databases under `./clusters/`
  (or `FACTORY_CLUSTERS_BASE`).

### Running a cluster by hand

Run once end to end (2026-12-04, with the boss's task order fixed by hand: see
`docs/known-issues.md`). Each agent is its own process, and every `claude` call counts against your
usage limits. Copy the demo cluster first, since this writes to its database. Its `cluster.yaml`
points at a container path, so set the database path for every terminal:

```bash
cp -r clusters/demo-date-arithmetic ~/demo && cd ~/demo
export CLUSTER_DB_PATH=db/cluster.db
cluster db reset
for r in boss coder critic; do cluster run-agent --role $r --once; done   # register the agents
cluster goal set "Write days_between(start, end) in dates.py ..."          # after registering
cluster tasks list
cluster run-agent --role boss --interval 60     # one terminal each, same cd and export
cluster run-agent --role coder --interval 60
cluster run-agent --role critic --interval 60
cluster approve <task-id>                       # once a task reaches review
```

Register the agents before `goal set`: the boss picks reviewers from the agents that have checked
in, and a task with none never leaves `peer_review`. Use the `cluster` command, not
`python -m runtime.cli`, inside a generated cluster: its `runtime/` directory is an old copy that
`python -m` would import instead.

## How it's designed

This is the intended flow. The Status section above says which steps don't run yet.

```
you
 |
 v
agent-factory create "your goal"
 |
 v
Factory Cluster  ─────────────────────────────────────
│  FactoryBossAgent   (decomposes goal → agent roles) │
│  FactoryResearcher  (identifies tool dependencies)   │
│  FactoryExecutor    (writes artifact files)          │
└─────────────────────────────────────────────────────
 |
 v
clusters/<name>/          ← self-contained project
├── docker-compose.yml
├── config/agents/*.yaml  ← per-agent system prompts + tool allowlists
├── db/cluster.db         ← seeded SQLite WAL database
└── launch.sh             ← docker compose up + env validation
 |
 v
./launch.sh               ← starts your cluster
 |
 v
Running Cluster  ─────────────────────────────────────
│  BossAgent      (heartbeat: decompose → assign → promote)  │
│  WorkerAgents   (heartbeat: execute → peer review)          │
│  Peer Review    (todo → in-progress → peer_review → review)  │
└─────────────────────────────────────────────────────
 |
 v
agent-factory approve <cluster> <task-id>  ← user sign-off
```

Every task moves through `todo → in-progress → peer_review → review → approved`. Workers claim
tasks by role and submit their output as a document. Reviewers approve or reject it, and any
rejection sends the task back to `in-progress`. Only the boss can promote a task to `review`, and
only you can approve it. The design decisions behind v0.1.0 are archived in `docs/planning/`.
