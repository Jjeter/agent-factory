"""Tests for `cluster run-agent` (runtime/cli.py) and the BaseAgent hooks it uses.

With no goal and no tasks, a tick makes no LLM calls, so these run real agents
against a real SQLite file without mocking `claude`.
"""
import asyncio
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from runtime.cli import _build_run_agent_config, _run_agent, _stop_handler, cluster_cli
from runtime.config import AgentConfig


@pytest.fixture
def cluster_dir(tmp_path: Path) -> Path:
    root = tmp_path / "my-cluster"
    agents = root / "config" / "agents"
    agents.mkdir(parents=True)
    (root / "config" / "cluster.yaml").write_text(
        "cluster_name: my-cluster\ngoal: Do things\ndb_path: db/cluster.db\n"
        "interval_seconds: 600.0\njitter_seconds: 30.0\n"
    )
    (agents / "boss.yaml").write_text("agent_id: boss-01\nagent_role: boss\n")
    (agents / "coder.yaml").write_text(
        "agent_id: coder-01\nagent_role: coder\nsystem_prompt: You code.\n"
    )
    return root


def _agent_rows(db: Path) -> dict[str, str]:
    with sqlite3.connect(db) as conn:
        return dict(conn.execute("SELECT agent_id, agent_role FROM agent_status").fetchall())


def _invoke(*args: str):
    return CliRunner().invoke(cluster_cli, ["run-agent", *args])


# ── --once end to end ────────────────────────────────────────────────────────


@pytest.mark.parametrize("role, agent_id", [("boss", "boss-01"), ("coder", "coder-01")])
def test_once_runs_a_tick_and_writes_state_in_cluster(cluster_dir, role, agent_id, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # relative paths must resolve against the cluster, not the cwd

    result = _invoke("--role", role, "--cluster-dir", str(cluster_dir), "--once")

    assert result.exit_code == 0, result.output
    db = cluster_dir / "db" / "cluster.db"
    assert _agent_rows(db) == {agent_id: role}
    state = json.loads((cluster_dir / "state" / f"{agent_id}.json").read_text())
    assert state["current_task_id"] is None
    assert not (elsewhere / "db").exists()


def test_boss_role_runs_boss_agent_and_others_run_workers(cluster_dir):
    from runtime.boss import BossAgent
    from runtime.worker import WorkerAgent

    seen = []

    async def fake_run(agent, db_path, once):
        seen.append(type(agent))

    with patch("runtime.cli._run_agent", new=fake_run):
        for role in ("boss", "coder"):
            assert _invoke("--role", role, "--cluster-dir", str(cluster_dir)).exit_code == 0
    assert seen == [BossAgent, WorkerAgent]


def test_missing_role_file_is_an_error(cluster_dir):
    result = _invoke("--role", "nope", "--cluster-dir", str(cluster_dir), "--once")
    assert result.exit_code != 0
    assert "No role file for 'nope'" in result.output


def test_db_path_option_overrides_config(cluster_dir, tmp_path):
    other = tmp_path / "other.db"
    result = _invoke("--role", "coder", "--cluster-dir", str(cluster_dir), "--db-path", str(other), "--once")
    assert result.exit_code == 0, result.output
    assert _agent_rows(other) == {"coder-01": "coder"}
    assert not (cluster_dir / "db" / "cluster.db").exists()


# ── config building ──────────────────────────────────────────────────────────


def test_config_resolves_paths_against_cluster_dir(cluster_dir):
    cfg = _build_run_agent_config(cluster_dir, "coder", None, None, None)
    assert isinstance(cfg, AgentConfig)
    assert cfg.db_path == str(cluster_dir / "db" / "cluster.db")
    assert cfg.workspace_dir == cluster_dir / "workspace"
    assert cfg.state_dir == cluster_dir / "state"
    assert cfg.system_prompt == "You code."
    assert (cfg.interval_seconds, cfg.jitter_seconds) == (600.0, 30.0)


def test_config_defaults_db_path_when_cluster_yaml_has_none(cluster_dir):
    (cluster_dir / "config" / "cluster.yaml").write_text("cluster_name: x\n")
    cfg = _build_run_agent_config(cluster_dir, "coder", None, None, None)
    assert cfg.db_path == str(cluster_dir / "db" / "cluster.db")


def test_interval_override_drops_configured_jitter(cluster_dir):
    cfg = _build_run_agent_config(cluster_dir, "coder", None, 10.0, None)
    assert (cfg.interval_seconds, cfg.jitter_seconds) == (10.0, 5.0)


def test_interval_and_jitter_overrides(cluster_dir):
    cfg = _build_run_agent_config(cluster_dir, "coder", None, 10.0, 2.0)
    assert (cfg.interval_seconds, cfg.jitter_seconds) == (10.0, 2.0)


def test_invalid_override_is_a_click_error(cluster_dir):
    with pytest.raises(click.ClickException, match="jitter_seconds"):
        _build_run_agent_config(cluster_dir, "coder", None, 10.0, 20.0)


# ── stopping ─────────────────────────────────────────────────────────────────


def test_stop_handler_stops_then_aborts():
    agent = MagicMock()
    agent.stop_requested = False
    task = MagicMock()
    handler = _stop_handler(agent, task)

    handler()
    agent.request_stop.assert_called_once()
    task.cancel.assert_not_called()

    agent.stop_requested = True
    handler()
    task.cancel.assert_called_once()


async def test_run_agent_loop_exits_when_stop_requested(cluster_dir):
    from runtime.worker import WorkerAgent

    cfg = _build_run_agent_config(cluster_dir, "coder", None, 0.05, None)
    agent = WorkerAgent(cfg)
    assert cfg.db_path
    asyncio.get_running_loop().call_later(0.3, agent.request_stop)
    await asyncio.wait_for(_run_agent(agent, Path(cfg.db_path), once=False), timeout=5)
    assert agent.stop_requested


async def test_run_agent_abort_cancels_agent(cluster_dir):
    """A cancelled agent task (the second signal) ends _run_agent without raising."""
    from runtime.worker import WorkerAgent

    cfg = _build_run_agent_config(cluster_dir, "coder", None, 60.0, None)
    agent = WorkerAgent(cfg)
    assert cfg.db_path
    real_create_task = asyncio.create_task
    created = []

    def capture(coro):
        task = real_create_task(coro)
        created.append(task)
        return task

    with patch("asyncio.create_task", side_effect=capture):
        runner = real_create_task(_run_agent(agent, Path(cfg.db_path), once=False))
        await asyncio.sleep(0.3)  # first tick done; agent sleeping for ~60s
        created[0].cancel()
        await asyncio.wait_for(runner, timeout=5)
    assert created[0].cancelled()


# ── entry points and related fixes ───────────────────────────────────────────


def test_python_m_runtime_cli_exposes_run_agent():
    """Generated clusters run `python -m runtime.cli run-agent --role <role>`."""
    out = subprocess.run(
        [sys.executable, "-m", "runtime.cli", "run-agent", "--help"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert "--role" in out


def test_add_role_writes_to_config_agents(tmp_path, monkeypatch):
    """add-role writes where run-agent reads: config/agents/<role>.yaml."""
    from factory.models import RoleSpec
    from runtime.cli import factory_cli

    base = tmp_path / "clusters"
    (base / "c1").mkdir(parents=True)
    monkeypatch.setenv("FACTORY_CLUSTERS_BASE", str(base))
    enriched = RoleSpec(
        name="analyst", responsibilities=["analyze"], personality_system_prompt="p", tool_allowlist=[]
    )
    with patch("factory.pipeline._enrich_one_role", new=AsyncMock(return_value=enriched)):
        result = CliRunner().invoke(factory_cli, ["add-role", "c1", "An analyst"])
    assert result.exit_code == 0, result.output
    assert (base / "c1" / "config" / "agents" / "analyst.yaml").exists()
    assert not (base / "c1" / "agents").exists()
