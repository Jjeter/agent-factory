"""Tests for the factory cluster's own agents: factory.boss, factory.workers, factory.runner."""
import json
import os
from unittest.mock import AsyncMock, patch

from runtime.config import AgentConfig
from runtime.database import DatabaseManager
from runtime.heartbeat import BaseAgent
from runtime.models import _now_iso
from runtime.worker import WorkerAgent

from factory.boss import _FACTORY_TASKS, FactoryBossAgent
from factory.workers import (
    FactoryExecutorAgent,
    FactoryResearcherAgent,
    FactorySecurityCheckerAgent,
)


async def _make_db(tmp_path) -> DatabaseManager:
    mgr = DatabaseManager(tmp_path / "factory.db")
    await mgr.up()
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO goals (id, title, description, status, created_at) "
            "VALUES ('goal-1', 'demo', 'Build a demo', 'active', ?)",
            (_now_iso(),),
        )
        await db.commit()
    finally:
        await db.close()
    return mgr


# ── FactoryBossAgent ─────────────────────────────────────────────────────────


async def test_factory_boss_emits_fixed_task_set(tmp_path):
    """decompose_goal inserts one todo task per _FACTORY_TASKS entry, with no LLM call."""
    mgr = await _make_db(tmp_path)
    boss = FactoryBossAgent(
        AgentConfig(agent_id="factory-boss-01", agent_role="boss", db_path=str(mgr._db_path))
    )
    # any LLM use would show up as a call on this mock
    with patch("runtime.boss.run_claude_structured", new=AsyncMock()) as mock_run:
        await boss.decompose_goal("goal-1", "Summarize PDFs")

    mock_run.assert_not_called()
    db = await mgr.open_read()
    try:
        cursor = await db.execute(
            "SELECT id, title, description, status, model_tier, assigned_role, reviewer_roles "
            "FROM tasks WHERE goal_id = 'goal-1'"
        )
        tasks = {row["title"]: row for row in await cursor.fetchall()}
        cursor = await db.execute("SELECT task_id, reviewer_id, status FROM task_reviews")
        reviews = await cursor.fetchall()
    finally:
        await db.close()

    assert set(tasks) == {spec["title"] for spec in _FACTORY_TASKS}
    for spec in _FACTORY_TASKS:
        row = tasks[spec["title"]]
        assert row["status"] == "todo"
        assert row["model_tier"] == spec["model_tier"]
        assert row["assigned_role"] == spec["assigned_role"]
        assert json.loads(row["reviewer_roles"]) == spec["reviewer_roles"]
        assert row["description"].endswith("Cluster goal: Summarize PDFs")

    # Every task gets exactly one pending review, from the factory critic.
    assert sorted(r["task_id"] for r in reviews) == sorted(row["id"] for row in tasks.values())
    assert {(r["reviewer_id"], r["status"]) for r in reviews} == {("factory-critic-01", "pending")}


# ── Factory workers ──────────────────────────────────────────────────────────


def test_factory_workers_are_worker_agents():
    for cls in (FactoryResearcherAgent, FactorySecurityCheckerAgent, FactoryExecutorAgent):
        assert issubclass(cls, WorkerAgent)
        assert cls.SYSTEM_PROMPT.strip()


# ── factory.runner ───────────────────────────────────────────────────────────


async def test_run_factory_starts_boss_and_workers(tmp_path):
    """run_factory starts the boss and all three workers against the given DB."""
    from factory import runner

    started: list[AgentConfig] = []

    async def fake_start(self):
        started.append(self._config)

    with patch.object(BaseAgent, "start", fake_start):
        await runner.run_factory("goal-1", str(tmp_path / "factory.db"))

    by_id = {cfg.agent_id: cfg for cfg in started}
    assert {aid: cfg.agent_role for aid, cfg in by_id.items()} == {
        "factory-boss-01": "boss",
        "factory-researcher-01": "researcher",
        "factory-security-checker-01": "security-checker",
        "factory-executor-01": "executor",
    }
    state_dir = tmp_path / "factory-home" / "state"  # FACTORY_HOME from conftest
    assert os.environ["FACTORY_HOME"] == str(tmp_path / "factory-home")
    for cfg in started:
        assert cfg.db_path == str(tmp_path / "factory.db")
        assert cfg.state_dir == state_dir
    assert state_dir.is_dir()
    # Staggered so the four agents don't hit the DB on the same tick.
    assert len({cfg.stagger_offset_seconds for cfg in started}) == 4
