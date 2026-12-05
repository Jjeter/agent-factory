"""Tests for runtime.heartbeat — BaseAgent heartbeat loop behaviors."""
import pytest

from runtime.config import AgentConfig
from runtime.heartbeat import BaseAgent


# FixedTickAgent: subclass that stops after a fixed number of ticks.
class FixedTickAgent(BaseAgent):
    """BaseAgent subclass that self-terminates after `ticks` _tick() calls."""

    def __init__(self, config, ticks: int):
        super().__init__(config)
        self._remaining = ticks

    async def _tick(self):
        await super()._tick()
        self._remaining -= 1
        if self._remaining <= 0:
            self._stop_event.set()


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

async def _init_db(db_file):
    """Initialize the agent_factory schema on a fresh SQLite file."""
    from runtime.database import DatabaseManager
    mgr = DatabaseManager(db_file)
    await mgr.up()


def _make_config(db_file, agent_id="agent-1", interval=0.05, stagger=0.0, jitter=0.0):
    """Return an AgentConfig pointed at a real SQLite file (no jitter unless asked)."""
    return AgentConfig(
        agent_id=agent_id,
        agent_role="worker",
        db_path=str(db_file),
        interval_seconds=interval,
        stagger_offset_seconds=stagger,
        jitter_seconds=jitter,
    )


# ---------------------------------------------------------------------------
# Stagger delay
# ---------------------------------------------------------------------------

async def test_stagger_delay(tmp_path):
    """Agent with stagger_offset_seconds=0.1 delays at least 0.09s before first tick."""
    import time

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    tick_times: list[float] = []

    class TimingAgent(BaseAgent):
        async def _tick(self):
            tick_times.append(time.monotonic())
            await super()._tick()
            self._stop_event.set()

    cfg = _make_config(db_file, stagger=0.1)
    agent = TimingAgent(cfg)
    start = time.monotonic()
    await agent.start()

    assert tick_times, "Agent must have executed at least one tick"
    elapsed = tick_times[0] - start
    assert elapsed >= 0.09, f"Expected stagger >= 0.09s, got {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# UPSERT — one row regardless of tick count
# ---------------------------------------------------------------------------

async def test_status_upsert(tmp_path):
    """Two ticks still yield exactly one agent_status row (UPSERT semantics)."""
    import aiosqlite

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    cfg = _make_config(db_file)
    agent = FixedTickAgent(cfg, ticks=2)
    await agent.start()

    async with aiosqlite.connect(str(db_file)) as conn:
        async with conn.execute(
            "SELECT COUNT(*) FROM agent_status WHERE agent_id = ?", (cfg.agent_id,)
        ) as cur:
            row = await cur.fetchone()
    assert row[0] == 1, f"Expected 1 agent_status row, got {row[0]}"


# ---------------------------------------------------------------------------
# Status transitions — working during tick, idle after
# ---------------------------------------------------------------------------

async def test_status_transitions(tmp_path):
    """status='working' during tick body, status='idle' after tick completes."""
    import aiosqlite

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    mid_tick_statuses: list[str] = []

    class StatusSnapshotAgent(BaseAgent):
        async def do_own_tasks(self):
            # Read status from DB while still inside the tick
            async with aiosqlite.connect(str(db_file)) as conn:
                async with conn.execute(
                    "SELECT status FROM agent_status WHERE agent_id = ?",
                    (self._config.agent_id,),
                ) as cur:
                    row = await cur.fetchone()
            if row:
                mid_tick_statuses.append(row[0])
            self._stop_event.set()

    cfg = _make_config(db_file)
    agent = StatusSnapshotAgent(cfg)
    await agent.start()

    assert mid_tick_statuses, "do_own_tasks must have been called"
    assert mid_tick_statuses[0] == "working", (
        f"Expected 'working' during tick, got '{mid_tick_statuses[0]}'"
    )

    # After start() returns the agent should be idle
    async with aiosqlite.connect(str(db_file)) as conn:
        async with conn.execute(
            "SELECT status FROM agent_status WHERE agent_id = ?", (cfg.agent_id,)
        ) as cur:
            final_row = await cur.fetchone()

    assert final_row is not None
    assert final_row[0] == "idle", f"Expected 'idle' after tick, got '{final_row[0]}'"


# ---------------------------------------------------------------------------
# State file written after tick
# ---------------------------------------------------------------------------

async def test_state_file_written(tmp_path, monkeypatch):
    """<state_dir>/<agent-id>.json exists with last_heartbeat and current_task_id."""
    import json
    import runtime.heartbeat as heartbeat_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    cfg = _make_config(db_file).model_copy(update={"state_dir": state_dir})
    agent = FixedTickAgent(cfg, ticks=1)
    await agent.start()

    state_file = state_dir / f"{cfg.agent_id}.json"
    assert state_file.exists(), f"State file not found: {state_file}"

    data = json.loads(state_file.read_text())
    assert "last_heartbeat" in data, "State file missing 'last_heartbeat' key"
    assert "current_task_id" in data, "State file missing 'current_task_id' key"


# ---------------------------------------------------------------------------
# Corrupt state file — logs warning, does not raise
# ---------------------------------------------------------------------------

async def test_state_file_corrupt(tmp_path, monkeypatch, caplog):
    """Corrupt <agent-id>.json at startup logs a warning and starts normally."""
    import logging
    import runtime.heartbeat as heartbeat_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    cfg = _make_config(db_file).model_copy(update={"state_dir": state_dir})

    # Pre-write corrupt JSON
    corrupt_file = state_dir / f"{cfg.agent_id}.json"
    corrupt_file.write_text("{this is not valid json!!!}")

    with caplog.at_level(logging.WARNING):
        agent = FixedTickAgent(cfg, ticks=1)
        await agent.start()  # Must not raise

    warning_msgs = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(
        "corrupt" in m.lower() or "missing" in m.lower() for m in warning_msgs
    ), f"Expected WARNING about corrupt/missing state file. Got: {warning_msgs}"


# ---------------------------------------------------------------------------
# CancelledError propagates — not swallowed
# ---------------------------------------------------------------------------

async def test_cancelled_error_propagates(tmp_path):
    """Cancelling agent.start() task raises CancelledError (not suppressed)."""
    import asyncio

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    class FirstTickAgent(FixedTickAgent):
        def __init__(self, config, ticks):
            super().__init__(config, ticks)
            self.ticked = asyncio.Event()

        async def _tick(self):
            await super()._tick()
            self.ticked.set()

    # A long interval and many ticks: after its first tick the agent sleeps, still running.
    cfg = _make_config(db_file, interval=10.0)
    agent = FirstTickAgent(cfg, ticks=10_000)

    task = asyncio.create_task(agent.start())

    # Cancel during the sleep after the first tick, not mid-tick: cancelling inside an
    # aiosqlite call leaves its worker thread finishing after the test's loop has closed.
    await asyncio.wait_for(agent.ticked.wait(), timeout=5)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# Stop event terminates loop gracefully
# ---------------------------------------------------------------------------

async def test_stop_event_graceful(tmp_path):
    """Setting _stop_event terminates the loop within interval + small buffer."""
    import asyncio

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    cfg = _make_config(db_file, interval=0.05)
    agent = FixedTickAgent(cfg, ticks=99)  # would run forever without stop

    task = asyncio.create_task(agent.start())
    await asyncio.sleep(0.03)
    agent._stop_event.set()

    timeout = cfg.interval_seconds * 2 + 0.5
    await asyncio.wait_for(task, timeout=timeout)  # raises TimeoutError if it hangs


# ---------------------------------------------------------------------------
# Two concurrent agents — no DB collision
# ---------------------------------------------------------------------------

async def test_two_agents_no_db_collision(tmp_path):
    """Two FixedTickAgents (3 ticks each) run concurrently without OperationalError."""
    import asyncio
    import aiosqlite

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    cfg1 = _make_config(db_file, agent_id="agent-1", interval=0.05, stagger=0.0)
    cfg2 = _make_config(db_file, agent_id="agent-2", interval=0.05, stagger=0.025)

    agent1 = FixedTickAgent(cfg1, ticks=3)
    agent2 = FixedTickAgent(cfg2, ticks=3)

    # Must complete without OperationalError ("database is locked")
    await asyncio.gather(agent1.start(), agent2.start())

    async with aiosqlite.connect(str(db_file)) as conn:
        async with conn.execute("SELECT COUNT(*) FROM agent_status") as cur:
            row = await cur.fetchone()

    assert row[0] == 2, f"Expected 2 agent_status rows, got {row[0]}"


# ---------------------------------------------------------------------------
# Hook order — do_peer_reviews before do_own_tasks
# ---------------------------------------------------------------------------

async def test_hook_order(tmp_path):
    """Within a tick, do_peer_reviews() executes before do_own_tasks()."""
    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    call_order: list[str] = []

    class OrderTrackingAgent(BaseAgent):
        async def do_peer_reviews(self):
            call_order.append("do_peer_reviews")

        async def do_own_tasks(self):
            call_order.append("do_own_tasks")
            self._stop_event.set()

    cfg = _make_config(db_file)
    agent = OrderTrackingAgent(cfg)
    await agent.start()

    assert call_order == ["do_peer_reviews", "do_own_tasks"], (
        f"Expected ['do_peer_reviews', 'do_own_tasks'], got {call_order}"
    )


# ---------------------------------------------------------------------------
# Jitter clamped — sleep never called with negative value
# ---------------------------------------------------------------------------

async def test_jitter_clamped(tmp_path):
    """Sleeps stay non-negative at minimum interval with the largest allowed jitter."""
    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    # Largest jitter the config allows (it must stay below the interval)
    cfg = _make_config(db_file, interval=0.01, jitter=0.009)
    agent = FixedTickAgent(cfg, ticks=5)

    # Should complete without ValueError from asyncio.sleep receiving a negative float
    await agent.start()


async def test_jitter_uses_configured_range(tmp_path, monkeypatch):
    """The sleep jitter is drawn from ±jitter_seconds, not a hardcoded range."""
    import random

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)
    calls = []

    def fake_uniform(a, b):
        calls.append((a, b))
        return a  # the low end, so each sleep is interval - jitter = 0.01s

    monkeypatch.setattr(random, "uniform", fake_uniform)
    cfg = _make_config(db_file, interval=2.51, jitter=2.5)
    await FixedTickAgent(cfg, ticks=2).start()

    assert calls and all(c == (-2.5, 2.5) for c in calls), calls


# ── Crash recovery ───────────────────────────


@pytest.mark.asyncio
async def test_crash_resume_in_progress_task(tmp_path):
    """On restart, WorkerAgent resumes the task still in-progress in the DB."""
    from runtime.worker import WorkerAgent
    from runtime.database import DatabaseManager
    from runtime.models import _uuid, _now_iso
    from unittest.mock import AsyncMock

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    cfg = _make_config(db_file, agent_id="worker-1")
    mgr = DatabaseManager(db_file)

    # Seed goal and task t1 (in-progress, assigned to this agent)
    goal_id = _uuid()
    task_id = "task-t1"
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO goals (id, title, description, status, created_at) VALUES (?, ?, ?, 'active', ?)",
            (goal_id, "Test Goal", "A test goal", _now_iso()),
        )
        await db.execute(
            "INSERT INTO tasks (id, goal_id, title, description, status, priority, "
            "model_tier, escalation_count, reviewer_roles, assigned_to, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'in-progress', 50, 'haiku', 0, '[]', ?, ?, ?)",
            (task_id, goal_id, "Task T1", "Do T1", "worker-1", _now_iso(), _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()

    worker = WorkerAgent(cfg)
    # Simulate what start() sets from state file: worker was executing task-t1 before crash
    worker._resumed_task_id = task_id

    # Mock _execute_task to avoid LLM call
    worker._execute_task = AsyncMock()

    await worker.do_own_tasks()

    # _execute_task was called with the resumed task row (id = task_id)
    worker._execute_task.assert_called_once()
    call_args = worker._execute_task.call_args[0]
    assert call_args[0]["id"] == task_id

    # _resumed_task_id was cleared after first tick
    assert worker._resumed_task_id is None


@pytest.mark.asyncio
async def test_crash_resume_skips_reassigned_task(tmp_path):
    """On restart, WorkerAgent skips resume if the task was re-assigned to another agent."""
    from runtime.worker import WorkerAgent
    from runtime.database import DatabaseManager
    from runtime.models import _uuid, _now_iso
    from unittest.mock import AsyncMock

    db_file = tmp_path / "agent.db"
    await _init_db(db_file)

    cfg = _make_config(db_file, agent_id="worker-1")
    mgr = DatabaseManager(db_file)

    # Seed goal and task t1 assigned to a DIFFERENT agent (re-assigned while this agent was down)
    goal_id = _uuid()
    task_id = "task-t2"
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO goals (id, title, description, status, created_at) VALUES (?, ?, ?, 'active', ?)",
            (goal_id, "Test Goal", "A test goal", _now_iso()),
        )
        await db.execute(
            "INSERT INTO tasks (id, goal_id, title, description, status, priority, "
            "model_tier, escalation_count, reviewer_roles, assigned_to, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'in-progress', 50, 'haiku', 0, '[]', ?, ?, ?)",
            # assigned to other-agent-99, NOT to worker-1
            (task_id, goal_id, "Task T2", "Do T2", "other-agent-99", _now_iso(), _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()

    worker = WorkerAgent(cfg)
    # State file said this worker was on task-t2 before crash, but DB shows re-assignment
    worker._resumed_task_id = task_id

    # Mock _execute_task to detect if it was called
    worker._execute_task = AsyncMock()
    # Also mock claiming so worker doesn't grab any task from normal flow
    worker._try_claim_task = AsyncMock(return_value=None)

    await worker.do_own_tasks()

    # _execute_task must NOT be called for the re-assigned task
    worker._execute_task.assert_not_called()

    # _resumed_task_id was cleared after first tick
    assert worker._resumed_task_id is None


def test_state_dir_defaults_to_package_state_dir(tmp_path):
    """With no state_dir configured, the state file goes to heartbeat.STATE_DIR."""
    import runtime.heartbeat as heartbeat_mod

    agent = FixedTickAgent(_make_config(tmp_path / "agent.db"), ticks=1)
    assert agent._state_path.parent == heartbeat_mod.STATE_DIR
