"""Click CLI entry points for cluster and agent-factory commands."""

import asyncio
import os
import re
import sqlite3 as _sqlite3
import subprocess
import sys
import time
from pathlib import Path

import click


@click.group()
def cluster_cli() -> None:
    """Cluster runtime management."""


@cluster_cli.group(name="db")
def db_group() -> None:
    """Database lifecycle commands."""


@db_group.command(name="up")
@click.option(
    "--db-path",
    default="cluster.db",
    envvar="CLUSTER_DB_PATH",
    show_default=True,
    help="Path to the SQLite database file.",
)
def db_up(db_path: str) -> None:
    """Initialize the cluster database schema (idempotent)."""
    asyncio.run(_do_up(Path(db_path)))
    click.echo(f"Database initialized: {db_path}")


async def _do_up(path: Path) -> None:
    from runtime.database import DatabaseManager

    mgr = DatabaseManager(path)
    await mgr.up()


@db_group.command(name="reset")
@click.option(
    "--db-path",
    default="cluster.db",
    envvar="CLUSTER_DB_PATH",
    show_default=True,
    help="Path to the SQLite database file.",
)
def db_reset(db_path: str) -> None:
    """Drop all tables and recreate schema. DESTRUCTIVE."""
    asyncio.run(_do_reset(Path(db_path)))
    click.echo(f"Database reset: {db_path}")


async def _do_reset(path: Path) -> None:
    from runtime.database import DatabaseManager

    mgr = DatabaseManager(path)
    await mgr.reset()


# ---------------------------------------------------------------------------
# cluster run-agent
# ---------------------------------------------------------------------------


def _build_run_agent_config(
    cluster_dir: Path,
    role: str,
    db_path: str | None,
    interval: float | None,
    jitter: float | None,
):
    """Merge config/cluster.yaml and config/agents/<role>.yaml, resolving paths and overrides.

    Relative paths (db_path, workspace_dir, state_dir) resolve against the cluster
    directory, not the shell's working directory. Defaults: db/cluster.db, workspace/,
    state/. Overriding the interval without a jitter drops the configured jitter so it
    falls back to min(30, interval / 2).
    """
    from runtime.config import AgentConfig, load_agent_config_dict

    role_path = cluster_dir / "config" / "agents" / f"{role}.yaml"
    if not role_path.exists():
        raise click.ClickException(f"No role file for '{role}': {role_path}")
    cluster_path = cluster_dir / "config" / "cluster.yaml"
    raw = load_agent_config_dict(role_path, cluster_path if cluster_path.exists() else None)

    def _resolve(value: str | Path) -> Path:
        path = Path(value).expanduser()
        return path if path.is_absolute() else cluster_dir / path

    raw["db_path"] = str(_resolve(db_path or raw.get("db_path") or "db/cluster.db"))
    raw["workspace_dir"] = _resolve(raw.get("workspace_dir") or "workspace")
    raw["state_dir"] = _resolve(raw.get("state_dir") or "state")
    if interval is not None:
        raw["interval_seconds"] = interval
        if jitter is None:
            raw.pop("jitter_seconds", None)
    if jitter is not None:
        raw["jitter_seconds"] = jitter
    try:
        return AgentConfig.model_validate(raw)
    except ValueError as exc:  # pydantic.ValidationError subclasses ValueError
        raise click.ClickException(f"Invalid config for '{role}': {exc}") from exc


def _stop_handler(agent, agent_task: "asyncio.Task") -> "callable":
    """First signal: stop after the current tick. Second: cancel the agent at once."""

    def _handle() -> None:
        if agent.stop_requested:
            click.echo("Aborting.", err=True)
            agent_task.cancel()
        else:
            click.echo(
                "Stopping after the current tick; send the signal again to abort.", err=True
            )
            agent.request_stop()

    return _handle


async def _run_agent(agent, db_path: Path, once: bool) -> None:
    import signal

    from runtime.database import DatabaseManager

    db_path.parent.mkdir(parents=True, exist_ok=True)
    await DatabaseManager(db_path).up()  # idempotent
    if once:
        await agent.run_once()
        return

    loop = asyncio.get_running_loop()
    agent_task = asyncio.create_task(agent.start())
    handler = _stop_handler(agent, agent_task)
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, handler)
    try:
        await agent_task
    except asyncio.CancelledError:
        pass
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)


@cluster_cli.command(name="run-agent")
@click.option("--role", required=True, help="Role to run; config/agents/<role>.yaml must exist.")
@click.option(
    "--cluster-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=".",
    show_default=True,
    help="Cluster directory containing config/cluster.yaml and config/agents/.",
)
@click.option(
    "--db-path",
    default=None,
    envvar="CLUSTER_DB_PATH",
    help="Database path, overriding cluster.yaml (relative paths resolve against --cluster-dir).",
)
@click.option("--interval", type=float, default=None, help="Override interval_seconds.")
@click.option("--jitter", type=float, default=None, help="Override jitter_seconds.")
@click.option("--once", is_flag=True, default=False, help="Run one heartbeat tick, then exit.")
def run_agent(
    role: str,
    cluster_dir: Path,
    db_path: str | None,
    interval: float | None,
    jitter: float | None,
    once: bool,
) -> None:
    """Run one agent of a cluster on this machine: the boss for --role boss, else a worker.

    LLM calls run the local `claude` CLI on your own login. Ctrl-C (or SIGTERM) stops
    after the current tick; a second one aborts.
    """
    import logging

    from runtime.boss import BossAgent
    from runtime.worker import WorkerAgent

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    config = _build_run_agent_config(cluster_dir.resolve(), role, db_path, interval, jitter)
    agent = BossAgent(config) if role == "boss" else WorkerAgent(config)
    click.echo(
        f"Running {config.agent_id} ({type(agent).__name__}) on {config.db_path}, "
        f"every {config.interval_seconds:g}s ± {config.jitter_seconds:g}s"
        + (" (one tick)" if once else ""),
        err=True,
    )
    asyncio.run(_run_agent(agent, Path(config.db_path), once))


@click.group()
def factory_cli() -> None:
    """Agent Factory management."""


# ---------------------------------------------------------------------------
# factory_cli: create / list / status / add-role subcommands
# ---------------------------------------------------------------------------


def _factory_home() -> Path:
    return Path(os.environ.get("FACTORY_HOME", Path.home() / ".agent-factory"))


def _clusters_base() -> Path:
    """Return the base directory for cluster output dirs.

    Reads FACTORY_CLUSTERS_BASE env var first (for testing), then defaults
    to Path.cwd() / 'clusters' per the project spec.
    """
    env_override = os.environ.get("FACTORY_CLUSTERS_BASE")
    if env_override:
        return Path(env_override)
    return Path.cwd() / "clusters"


def _slugify(goal: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:50]


@factory_cli.command(name="create")
@click.argument("goal")
@click.option("--name", default=None, help="Cluster name slug (auto-generated from goal if omitted)")
@click.option("--force", is_flag=True, default=False, help="Overwrite existing cluster directory")
def factory_create(goal: str, name: str | None, force: bool) -> None:
    """Create a new agent cluster from a natural-language goal (fire-and-forget)."""
    asyncio.run(_do_factory_create(goal, name, force))


async def _do_factory_create(goal: str, name: str | None, force: bool) -> None:
    from runtime.database import DatabaseManager
    from runtime.models import _uuid, _now_iso

    cluster_name = name or _slugify(goal)
    factory_home = _factory_home()
    cluster_dir = _clusters_base() / cluster_name

    if cluster_dir.exists() and not force:
        raise click.ClickException(
            f"Cluster '{cluster_name}' already exists at {cluster_dir}. Use --force to overwrite."
        )

    factory_db = factory_home / "factory.db"
    factory_home.mkdir(parents=True, exist_ok=True)

    mgr = DatabaseManager(factory_db)
    await mgr.up()

    goal_id = _uuid()
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO goals (id, title, description, status, created_at) VALUES (?, ?, ?, 'active', ?)",
            (goal_id, cluster_name, goal, _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()

    cluster_dir.mkdir(parents=True, exist_ok=True)

    subprocess.Popen(
        [sys.executable, "-m", "factory.runner", goal_id, str(factory_db)],
        close_fds=True,
    )

    click.echo(f"Factory job started: {cluster_name}")
    click.echo(f"  Factory DB: {factory_db}")
    click.echo(f"  Track progress: agent-factory status {cluster_name}")
    click.echo(f"  Cluster output: ./clusters/{cluster_name}/ (when complete)")


@factory_cli.command(name="list")
def factory_list() -> None:
    """List all factory cluster jobs."""
    asyncio.run(_do_factory_list())


async def _do_factory_list() -> None:
    from runtime.database import DatabaseManager

    factory_db = _factory_home() / "factory.db"
    if not factory_db.exists():
        click.echo("No factory jobs found.")
        return

    mgr = DatabaseManager(factory_db)
    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT title, status, created_at FROM goals ORDER BY created_at DESC"
        ) as cur:
            rows = await cur.fetchall()
    finally:
        await db.close()

    if not rows:
        click.echo("No factory jobs found.")
        return

    from tabulate import tabulate

    table = [[r["title"], r["status"], r["created_at"]] for r in rows]
    click.echo(tabulate(table, headers=["Name", "Status", "Created"], tablefmt="simple"))


@factory_cli.command(name="status")
@click.argument("name")
def factory_status(name: str) -> None:
    """Show status of a factory job."""
    asyncio.run(_do_factory_status(name))


async def _do_factory_status(name: str) -> None:
    from runtime.database import DatabaseManager

    factory_db = _factory_home() / "factory.db"
    if not factory_db.exists():
        click.echo(f"Factory job '{name}' not found (no factory DB).")
        return

    mgr = DatabaseManager(factory_db)
    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT id, title, status FROM goals WHERE title = ?", (name,)
        ) as cur:
            goal_row = await cur.fetchone()

        if goal_row is None:
            click.echo(f"Factory job '{name}' not found.")
            return

        goal_id = goal_row["id"]
        goal_status = goal_row["status"]

        async with db.execute(
            "SELECT id, title, status, assigned_to FROM tasks WHERE goal_id = ? ORDER BY priority DESC",
            (goal_id,),
        ) as cur:
            task_rows = await cur.fetchall()
    finally:
        await db.close()

    click.echo(f"\nFactory: {name}  [{goal_status.upper()}]\n")

    if task_rows:
        from tabulate import tabulate

        table = [
            [r["id"][:8], r["title"], r["status"], r["assigned_to"] or "\u2014"]
            for r in task_rows
        ]
        headers = ["ID", "Title", "Status", "Assigned To"]
        click.echo(tabulate(table, headers=headers, tablefmt="simple"))

    if goal_status == "completed":
        click.echo(f"\nCluster ready: ./clusters/{name}/")
        click.echo(f"  Launch: cd clusters/{name} && ./launch.sh")


@factory_cli.command(name="add-role")
@click.argument("cluster_name")
@click.argument("role_description")
def factory_add_role(cluster_name: str, role_description: str) -> None:
    """Add a new agent role to an existing cluster."""
    asyncio.run(_do_factory_add_role(cluster_name, role_description))


async def _do_factory_add_role(cluster_name: str, role_description: str) -> None:
    cluster_dir = _clusters_base() / cluster_name
    if not cluster_dir.exists():
        click.echo(f"Cluster '{cluster_name}' not found at {cluster_dir}.")
        return

    from factory.pipeline import _enrich_one_role
    from factory.models import RoleSpec
    from factory.generator import render_agent_yaml, render_docker_compose

    role_slug = _slugify(role_description)
    base_role = RoleSpec(
        name=role_slug,
        responsibilities=[role_description],
        personality_system_prompt=f"You are the {role_slug} agent. {role_description}",
        tool_allowlist=[],
    )
    enriched_role = await _enrich_one_role(base_role)

    agents_dir = cluster_dir / "config" / "agents"  # where run-agent looks for role files
    agents_dir.mkdir(parents=True, exist_ok=True)
    role_yaml_path = agents_dir / f"{enriched_role.name}.yaml"
    role_yaml_path.write_text(render_agent_yaml(enriched_role), encoding="utf-8")

    # Re-render docker-compose with all existing roles + new role
    existing_roles: list[RoleSpec] = []
    for yaml_file in sorted(agents_dir.glob("*.yaml")):
        if yaml_file.stem not in ("boss", "critic"):
            import yaml as _yaml
            raw = _yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
            existing_roles.append(
                RoleSpec(
                    name=raw.get("agent_role", yaml_file.stem),
                    responsibilities=[],
                    personality_system_prompt=raw.get("system_prompt", ""),
                    tool_allowlist=raw.get("tool_allowlist", []),
                )
            )

    compose_path = cluster_dir / "docker-compose.yml"
    compose_path.write_text(
        render_docker_compose(cluster_name, existing_roles), encoding="utf-8"
    )

    click.echo(f"Role '{enriched_role.name}' added to {cluster_name}. Restart with ./launch.sh to activate.")


# ---------------------------------------------------------------------------
# factory_cli: approve / logs subcommands
# ---------------------------------------------------------------------------


@factory_cli.command(name="approve")
@click.argument("cluster_name")
@click.argument("task_id")
def factory_approve(cluster_name: str, task_id: str) -> None:
    """Approve a task in 'review' state within a named cluster."""
    asyncio.run(_do_factory_approve(cluster_name, task_id))


async def _do_factory_approve(cluster_name: str, task_id: str) -> None:
    from runtime.database import DatabaseManager

    cluster_db = _clusters_base() / cluster_name / "db" / "cluster.db"
    if not cluster_db.exists():
        click.echo(f"Cluster '{cluster_name}' not found.")
        return

    mgr = DatabaseManager(cluster_db)
    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT id, title, status FROM tasks WHERE id = ?", (task_id,)
        ) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()

    if row is None:
        click.echo(f"Task '{task_id}' not found in cluster '{cluster_name}'.")
        return

    if row["status"] != "review":
        click.echo(
            f"Task '{task_id[:8]}' is in '{row['status']}' state, not 'review'. Cannot approve."
        )
        return

    from runtime.models import _now_iso

    db = await mgr.open_write()
    try:
        await db.execute(
            "UPDATE tasks SET status = 'approved', updated_at = ? WHERE id = ?",
            (_now_iso(), task_id),
        )
        await db.commit()
    finally:
        await db.close()

    click.echo(f"Approved: {row['title']} ({task_id[:8]})")
    click.echo(f"  Cluster: {cluster_name}")
    click.echo(f"  Status: approved")


@factory_cli.command(name="logs")
@click.argument("cluster_name")
@click.option("--tail", default=50, help="Number of most recent entries to show.")
@click.option("--agent", "agent_filter", default=None, help="Filter by agent ID.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON list.")
def factory_logs(cluster_name: str, tail: int, agent_filter: str | None, as_json: bool) -> None:
    """Show the activity log for a named cluster."""
    asyncio.run(_do_factory_logs(cluster_name, tail, agent_filter, as_json))


async def _do_factory_logs(
    cluster_name: str, tail: int, agent_filter: str | None, as_json: bool
) -> None:
    from runtime.database import DatabaseManager

    cluster_db = _clusters_base() / cluster_name / "db" / "cluster.db"
    if not cluster_db.exists():
        click.echo(f"Cluster '{cluster_name}' not found.")
        return

    mgr = DatabaseManager(cluster_db)
    sql = "SELECT created_at, agent_id, action, details FROM activity_log"
    params: list = []
    if agent_filter:
        sql += " WHERE agent_id = ?"
        params.append(agent_filter)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(tail)

    db = await mgr.open_read()
    try:
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
    finally:
        await db.close()

    if not rows:
        click.echo("No activity log entries found.")
        return

    if as_json:
        import json as _json

        click.echo(_json.dumps([dict(r) for r in rows], indent=2))
    else:
        from tabulate import tabulate

        table = [
            [
                r["created_at"],
                r["agent_id"],
                r["action"],
                (r["details"] or "")[:40] + ("..." if r["details"] and len(r["details"]) > 40 else ""),
            ]
            for r in rows
        ]
        click.echo(
            tabulate(table, headers=["Timestamp", "Agent", "Action", "Details"], tablefmt="simple")
        )


# ---------------------------------------------------------------------------
# factory_cli: demo subcommand
# ---------------------------------------------------------------------------


@factory_cli.command(name="demo")
def factory_demo() -> None:
    """Run a live demo: factory creates a coding cluster and you watch it work."""
    asyncio.run(_do_demo_setup())
    _poll_demo_until_approved(
        str(_clusters_base() / "demo-date-arithmetic" / "db" / "cluster.db"),
        poll_interval=5.0,
    )


async def _do_demo_setup() -> None:
    """Create demo cluster goal in factory DB and start factory runner subprocess."""
    from runtime.database import DatabaseManager
    from runtime.models import _uuid, _now_iso

    demo_goal = "Write a Python utility library for date arithmetic"
    cluster_name = "demo-date-arithmetic"
    factory_home = _factory_home()
    factory_db = factory_home / "factory.db"
    factory_home.mkdir(parents=True, exist_ok=True)
    cluster_dir = _clusters_base() / cluster_name
    cluster_dir.mkdir(parents=True, exist_ok=True)

    mgr = DatabaseManager(factory_db)
    await mgr.up()
    goal_id = _uuid()
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO goals (id, title, description, status, created_at) VALUES (?, ?, ?, 'active', ?)",
            (goal_id, cluster_name, demo_goal, _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()

    subprocess.Popen(
        [sys.executable, "-m", "factory.runner", goal_id, str(factory_db)],
        close_fds=True,
    )

    click.echo(f"Demo cluster '{cluster_name}' started. Watching for task completion...")
    click.echo(f"  Goal: {demo_goal}")
    click.echo(f"  Cluster output: {_clusters_base() / cluster_name}/")
    click.echo()


def _poll_demo_until_approved(cluster_db_path: str, poll_interval: float = 5.0) -> None:
    """Synchronous polling loop — reads cluster DB and overwrites current line with \\r."""
    while True:
        try:
            conn = _sqlite3.connect(cluster_db_path)
            conn.row_factory = _sqlite3.Row
            cur = conn.execute("SELECT status, COUNT(*) as cnt FROM tasks GROUP BY status")
            counts = {row["status"]: row["cnt"] for row in cur.fetchall()}
            conn.close()
        except _sqlite3.OperationalError:
            counts = {}
        approved = counts.get("approved", 0)
        review = counts.get("review", 0)
        in_progress = counts.get("in-progress", 0)
        todo = counts.get("todo", 0)
        sys.stdout.write(
            f"\r  todo={todo} | in-progress={in_progress} | review={review} | approved={approved}   "
        )
        sys.stdout.flush()
        if approved >= 1:
            break
        time.sleep(poll_interval)
    print()
    click.echo("\nAt least one task reached 'approved'. Use 'agent-factory approve' for final sign-off.")


# ---------------------------------------------------------------------------
# cluster goal subcommands
# ---------------------------------------------------------------------------


@cluster_cli.group(name="goal")
def goal_group() -> None:
    """Goal management commands."""


@goal_group.command(name="set")
@click.argument("description")
@click.option(
    "--db-path",
    default="cluster.db",
    envvar="CLUSTER_DB_PATH",
    show_default=True,
    help="Path to the SQLite database file.",
)
def goal_set(description: str, db_path: str) -> None:
    """Set or update the active goal. Archives any existing active goal."""
    asyncio.run(_do_goal_set(Path(db_path), description))
    click.echo("Goal set and decomposed into tasks; see `cluster tasks list`.")


async def _do_goal_set(db_path: Path, description: str) -> None:
    from runtime.database import DatabaseManager
    from runtime.models import _uuid, _now_iso

    mgr = DatabaseManager(db_path)
    # Archive any existing active goal
    db = await mgr.open_write()
    try:
        await db.execute(
            "UPDATE goals SET status = 'archived' WHERE status = 'active'"
        )
        await db.commit()
    finally:
        await db.close()

    goal_id = _uuid()
    title = description[:80] + ("..." if len(description) > 80 else "")
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO goals (id, title, description, status, created_at) VALUES (?, ?, ?, 'active', ?)",
            (goal_id, title, description, _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()

    # Trigger immediate decomposition via BossAgent
    from runtime.config import AgentConfig
    from runtime.boss import BossAgent

    config = AgentConfig(agent_id="boss-cli", agent_role="boss", db_path=str(db_path))
    boss = BossAgent(config)
    await boss.decompose_goal(goal_id, description)


# ---------------------------------------------------------------------------
# cluster tasks subcommands
# ---------------------------------------------------------------------------


@cluster_cli.group(name="tasks")
def tasks_group() -> None:
    """Task management commands."""


@tasks_group.command(name="list")
@click.option("--status", default=None, help="Filter by task status.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON array.")
@click.option(
    "--db-path",
    default="cluster.db",
    envvar="CLUSTER_DB_PATH",
    show_default=True,
    help="Path to the SQLite database file.",
)
def tasks_list(status: str | None, as_json: bool, db_path: str) -> None:
    """List tasks with optional status filter."""
    rows = asyncio.run(_fetch_tasks_rows(Path(db_path), status))
    if as_json:
        import json as _json

        click.echo(_json.dumps(rows, indent=2))
    else:
        from tabulate import tabulate

        table_rows = [
            [r["id"], r["title"], r["status"], r["assigned_to"], r["model_tier"], r["priority"]]
            for r in rows
        ]
        headers = ["ID", "Title", "Status", "Assigned To", "Tier", "Priority"]
        click.echo(tabulate(table_rows, headers=headers, tablefmt="simple"))


async def _fetch_tasks_rows(db_path: Path, status: str | None) -> list[dict]:
    from runtime.database import DatabaseManager

    mgr = DatabaseManager(db_path)
    db = await mgr.open_read()
    try:
        sql = (
            "SELECT id, title, status, assigned_to, model_tier, priority "
            "FROM tasks"
        )
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (status,)
        sql += " ORDER BY priority DESC"
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [
            {
                "id": r["id"][:8],
                "title": r["title"],
                "status": r["status"],
                "assigned_to": r["assigned_to"] or "\u2014",
                "model_tier": r["model_tier"],
                "priority": r["priority"],
            }
            for r in rows
        ]
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# cluster agents subcommands
# ---------------------------------------------------------------------------


@cluster_cli.group(name="agents")
def agents_group() -> None:
    """Agent status commands."""


@agents_group.command(name="status")
@click.option(
    "--db-path",
    default="cluster.db",
    envvar="CLUSTER_DB_PATH",
    show_default=True,
    help="Path to the SQLite database file.",
)
def agents_status(db_path: str) -> None:
    """Show all agents and their last heartbeat."""
    rows = asyncio.run(_fetch_agents_rows(Path(db_path)))
    from tabulate import tabulate

    headers = ["Agent ID", "Role", "Status", "Last Heartbeat", "Current Task"]
    click.echo(tabulate(rows, headers=headers, tablefmt="simple"))


async def _fetch_agents_rows(db_path: Path) -> list[list]:
    from runtime.database import DatabaseManager

    mgr = DatabaseManager(db_path)
    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT agent_id, agent_role, status, last_heartbeat, current_task FROM agent_status"
        ) as cur:
            rows = await cur.fetchall()
        return [
            [
                r["agent_id"],
                r["agent_role"],
                r["status"],
                r["last_heartbeat"] or "\u2014",
                r["current_task"] or "\u2014",
            ]
            for r in rows
        ]
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# cluster approve command
# ---------------------------------------------------------------------------


@cluster_cli.command(name="approve")
@click.argument("task_id")
@click.option(
    "--db-path",
    default="cluster.db",
    envvar="CLUSTER_DB_PATH",
    show_default=True,
    help="Path to the SQLite database file.",
)
def approve_task(task_id: str, db_path: str) -> None:
    """Approve a task that is in 'review' state."""
    try:
        asyncio.run(_do_approve(Path(db_path), task_id))
        click.echo(f"Task {task_id[:8]} approved.")
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1)


async def _do_approve(db_path: Path, task_id: str) -> None:
    from runtime.database import DatabaseManager
    from runtime.models import _now_iso, TaskStatus
    from runtime.state_machine import TaskStateMachine, InvalidTransitionError

    mgr = DatabaseManager(db_path)
    db = await mgr.open_read()
    try:
        # Accept the 8-character IDs `cluster tasks list` shows, if they match one task.
        prefix = task_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        async with db.execute(
            "SELECT id, status FROM tasks WHERE id = ? OR id LIKE ? ESCAPE '\\'",
            (task_id, prefix + "%"),
        ) as cur:
            rows = await cur.fetchall()
    finally:
        await db.close()

    exact = [r for r in rows if r["id"] == task_id]
    if exact:
        rows = exact
    if not rows:
        raise ValueError(f"Task {task_id!r} not found")
    if len(rows) > 1:
        raise ValueError(f"Task ID {task_id!r} matches {len(rows)} tasks; give more of it")
    row = rows[0]
    task_id = row["id"]

    # Validate transition using TaskStateMachine — raises InvalidTransitionError if not in 'review'
    machine = TaskStateMachine()
    machine.apply(TaskStatus(row["status"]), TaskStatus.APPROVED)

    db = await mgr.open_write()
    try:
        await db.execute(
            "UPDATE tasks SET status = 'approved', updated_at = ? WHERE id = ?",
            (_now_iso(), task_id),
        )
        await db.commit()
    finally:
        await db.close()


if __name__ == "__main__":
    # `python -m runtime.cli <command>` runs the cluster CLI (e.g. run-agent).
    cluster_cli()
