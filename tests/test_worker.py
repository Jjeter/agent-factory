"""WorkerAgent unit tests.

Groups:
  - Structure (subclass check)
  - Config fields (system_prompt + tool_allowlist — covered in test_config.py)
  - Config merge (cluster.yaml base + role overlay)
  - Schema migration (assigned_role column idempotent)
  - Resume-first claiming
  - Role-based claim query
  - Atomic claim guard
  - First execution prompt (title + description only)
  - Re-execution prompt (includes prior doc + feedback)
  - Full execution cycle (doc inserted, comment posted, peer_review status)
  - Document version increments on re-submission
  - _fetch_pending_reviews filters by reviewer and status
  - Peer review always uses sonnet tier
  - Review requests ReviewDecision's JSON schema with read-only tools
  - After review: task_comment inserted + task_reviews row updated
  - Peer review prompt excludes prior reviewer comments
  - Review skips gracefully when task has no document
  - No tasks available: do_own_tasks returns without error
"""
import json
import pytest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from runtime.claude_cli import ClaudeCLIError, ClaudeResult
from runtime.config import AgentConfig
from runtime.database import DatabaseManager
from runtime.models import _uuid, _now_iso


def _patch_claude(text="Output.", structured=None, side_effect=None):
    """Patch the worker's `claude -p` call with a canned ClaudeResult."""
    mock = AsyncMock(return_value=ClaudeResult(text=text, structured=structured))
    if side_effect is not None:
        mock.side_effect = side_effect
    return patch("runtime.worker.run_claude", mock)


# ---------------------------------------------------------------------------
# Shared async helpers (mirrors test_boss.py pattern)
# ---------------------------------------------------------------------------


async def _make_db(tmp_path: Path) -> DatabaseManager:
    """Create an initialized test DB backed by a tmp file."""
    db_file = tmp_path / "test.db"
    mgr = DatabaseManager(db_file)
    await mgr.up()
    return mgr


async def _insert_goal(mgr: DatabaseManager, goal_id: str, title: str = "Test Goal") -> None:
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO goals (id, title, description, status, created_at) VALUES (?, ?, ?, ?, ?)",
            (goal_id, title, "A test goal description", "active", _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()


async def _insert_task(
    mgr: DatabaseManager,
    task_id: str,
    goal_id: str,
    status: str,
    model_tier: str = "haiku",
    assigned_to: str | None = None,
) -> None:
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO tasks (id, goal_id, title, description, status, priority, model_tier, "
            "escalation_count, reviewer_roles, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                goal_id,
                "Test Task",
                "Do the thing",
                status,
                50,
                model_tier,
                0,
                json.dumps(["writer", "strategist"]),
                _now_iso(),
                _now_iso(),
            ),
        )
        if assigned_to is not None:
            await db.execute(
                "UPDATE tasks SET assigned_to = ? WHERE id = ?",
                (assigned_to, task_id),
            )
        await db.commit()
    finally:
        await db.close()


async def _insert_task_with_role(
    mgr: DatabaseManager,
    task_id: str,
    goal_id: str,
    status: str,
    assigned_role: str,
    assigned_to: str | None = None,
    model_tier: str = "haiku",
) -> None:
    """Insert a task with assigned_role set (required for role-based claiming tests)."""
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO tasks (id, goal_id, title, description, status, priority, model_tier, "
            "escalation_count, assigned_role, reviewer_roles, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id,
                goal_id,
                "Role Task",
                "Do the role thing",
                status,
                50,
                model_tier,
                0,
                assigned_role,
                json.dumps(["writer", "strategist"]),
                _now_iso(),
                _now_iso(),
            ),
        )
        if assigned_to is not None:
            await db.execute(
                "UPDATE tasks SET assigned_to = ? WHERE id = ?",
                (assigned_to, task_id),
            )
        await db.commit()
    finally:
        await db.close()


async def _insert_review(
    mgr: DatabaseManager, task_id: str, reviewer_id: str, status: str = "pending"
) -> None:
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT OR REPLACE INTO task_reviews (id, task_id, reviewer_id, status, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (_uuid(), task_id, reviewer_id, status, _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()


async def _insert_document(
    mgr: DatabaseManager,
    task_id: str,
    content: str,
    version: int = 1,
    created_by: str = "worker-1",
) -> str:
    """Insert a document row for a task. Returns the document id."""
    doc_id = _uuid()
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO documents (id, task_id, title, content, version, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (doc_id, task_id, "Task Output", content, version, created_by, _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()
    return doc_id


def _make_worker(mgr: DatabaseManager, agent_id: str = "worker-1", agent_role: str = "researcher"):
    import runtime.worker as worker_mod
    WorkerAgent = worker_mod.WorkerAgent
    config = AgentConfig(
        agent_id=agent_id,
        agent_role=agent_role,
        interval_seconds=600.0,
        db_path=str(mgr._db_path),
        workspace_dir=Path(mgr._db_path).parent / "workspace",
    )
    return WorkerAgent(config)


# ---------------------------------------------------------------------------
# WorkerAgent subclasses BaseAgent
# ---------------------------------------------------------------------------


def test_worker_agent_is_base_agent():
    """WorkerAgent subclasses BaseAgent and exposes do_peer_reviews + do_own_tasks."""
    from runtime.worker import WorkerAgent
    from runtime.heartbeat import BaseAgent

    config = AgentConfig(agent_id="worker-1", agent_role="researcher", interval_seconds=600.0)
    worker = WorkerAgent(config)
    assert isinstance(worker, BaseAgent)
    assert hasattr(worker, "do_peer_reviews")
    assert hasattr(worker, "do_own_tasks")


# ---------------------------------------------------------------------------
# AgentConfig has system_prompt and tool_allowlist fields
# ---------------------------------------------------------------------------


def test_agent_config_has_system_prompt_and_tool_allowlist_fields():
    """AgentConfig exposes system_prompt (str) and tool_allowlist (list[str]) fields."""
    config = AgentConfig(
        agent_id="researcher-1",
        agent_role="researcher",
        interval_seconds=600.0,
        system_prompt="You are a researcher.",
        tool_allowlist=["search", "read_file"],
    )
    assert config.system_prompt == "You are a researcher."
    assert config.tool_allowlist == ["search", "read_file"]


# ---------------------------------------------------------------------------
# load_agent_config merges cluster.yaml + role YAML
# ---------------------------------------------------------------------------


def test_load_agent_config_role_wins_on_conflict(tmp_path):
    """Role YAML overrides cluster.yaml on conflicting fields."""
    from runtime.config import load_agent_config

    cluster_yaml = tmp_path / "cluster.yaml"
    cluster_yaml.write_text(
        "db_path: /shared/cluster.db\ninterval_seconds: 300.0\njitter_seconds: 10.0\n"
    )
    role_yaml = tmp_path / "researcher.yaml"
    role_yaml.write_text(
        "agent_id: researcher-1\nagent_role: researcher\n"
        "stagger_offset_seconds: 5.0\n"
        "system_prompt: You are a researcher.\n"
        "tool_allowlist: []\n"
    )
    cfg = load_agent_config(role_yaml, cluster_config_path=cluster_yaml)
    # Role fields present
    assert cfg.agent_id == "researcher-1"
    assert cfg.agent_role == "researcher"
    # Cluster defaults merged in
    assert cfg.db_path == "/shared/cluster.db"
    assert cfg.interval_seconds == 300.0
    # Role-specific fields preserved
    assert cfg.system_prompt == "You are a researcher."


# ---------------------------------------------------------------------------
# DatabaseManager.up() adds assigned_role column idempotently
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_schema_up_assigned_role_idempotent(tmp_path):
    """Calling mgr.up() twice does not raise; assigned_role column exists."""
    mgr = await _make_db(tmp_path)
    # Second call must not raise
    await mgr.up()
    db = await mgr.open_read()
    try:
        async with db.execute("PRAGMA table_info(tasks)") as cur:
            cols = await cur.fetchall()
    finally:
        await db.close()
    col_names = [c["name"] for c in cols]
    assert "assigned_role" in col_names


@pytest.mark.asyncio
async def test_schema_migration_idempotent(tmp_path):
    """DatabaseManager.up() is idempotent; assigned_role column survives two calls."""
    import runtime.database as db_mod
    DatabaseManager = db_mod.DatabaseManager

    db_path = tmp_path / "migration_test.db"
    mgr = DatabaseManager(db_path)

    # First call creates schema + adds assigned_role column
    await mgr.up()
    # Second call must not raise (idempotent ALTER TABLE)
    await mgr.up()

    # Verify assigned_role column exists
    db = await mgr.open_read()
    try:
        async with db.execute("PRAGMA table_info(tasks)") as cur:
            cols = await cur.fetchall()
    finally:
        await db.close()

    col_names = [c["name"] for c in cols]
    assert "assigned_role" in col_names, (
        f"assigned_role column missing from tasks table. Columns: {col_names}"
    )


# ---------------------------------------------------------------------------
# Resume-first: existing in-progress task claimed before todo
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_do_own_tasks_resumes_in_progress_task(tmp_path):
    """do_own_tasks picks up own in-progress task before claiming from todo."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    in_progress_id = _uuid()
    todo_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(
        mgr, in_progress_id, goal_id, "in-progress", "researcher", assigned_to="worker-1"
    )
    await _insert_task_with_role(mgr, todo_id, goal_id, "todo", "researcher")

    worker = _make_worker(mgr)
    with _patch_claude(text="Research findings here."):
        await worker.do_own_tasks()

    # The in-progress task should be submitted (peer_review), not the todo task
    db = await mgr.open_read()
    try:
        async with db.execute("SELECT status FROM tasks WHERE id = ?", (in_progress_id,)) as cur:
            row = await cur.fetchone()
        async with db.execute("SELECT status FROM tasks WHERE id = ?", (todo_id,)) as cur:
            todo_row = await cur.fetchone()
    finally:
        await db.close()
    assert row["status"] == "peer_review"
    assert todo_row["status"] == "todo"


# ---------------------------------------------------------------------------
# Claim query filters by assigned_role (not agent_id)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claim_filters_by_assigned_role(tmp_path):
    """Worker only claims tasks whose assigned_role matches the worker's role."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    researcher_task_id = _uuid()
    writer_task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, researcher_task_id, goal_id, "todo", "researcher")
    await _insert_task_with_role(mgr, writer_task_id, goal_id, "todo", "writer")

    worker = _make_worker(mgr, agent_role="researcher")
    with _patch_claude(text="Research done."):
        await worker.do_own_tasks()

    db = await mgr.open_read()
    try:
        async with db.execute("SELECT status FROM tasks WHERE id = ?", (researcher_task_id,)) as cur:
            res_row = await cur.fetchone()
        async with db.execute("SELECT status FROM tasks WHERE id = ?", (writer_task_id,)) as cur:
            writer_row = await cur.fetchone()
    finally:
        await db.close()
    # Researcher task should have been claimed and submitted
    assert res_row["status"] == "peer_review"
    # Writer task must remain untouched
    assert writer_row["status"] == "todo"


# ---------------------------------------------------------------------------
# Atomic claim guard prevents double-claim
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_atomic_claim_guard_rowcount_zero_returns(tmp_path):
    """If UPDATE rowcount=0 (lost race), do_own_tasks returns without error."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "todo", "researcher")

    worker = _make_worker(mgr)

    # Simulate a lost race by marking task in-progress by another agent between SELECT and UPDATE
    async def steal_task(*args, **kwargs):
        db = await mgr.open_write()
        try:
            await db.execute(
                "UPDATE tasks SET status = 'in-progress', assigned_to = 'other-worker' WHERE id = ?",
                (task_id,),
            )
            await db.commit()
        finally:
            await db.close()
        return MagicMock(rowcount=0)

    with patch.object(worker, "_try_claim_task", new_callable=AsyncMock) as mock_claim:
        mock_claim.return_value = None  # None = lost race, no task claimed
        # Should return gracefully without error
        await worker.do_own_tasks()

    mock_claim.assert_called_once()


# ---------------------------------------------------------------------------
# First execution prompt contains only title + description
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_execution_prompt_no_prior_doc(tmp_path):
    """LLM prompt for first execution contains task title + description only."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "todo", "researcher")

    worker = _make_worker(mgr)
    captured_messages = []

    async def capture_create(prompt, **kwargs):
        captured_messages.append(prompt)
        return ClaudeResult(text="Initial research findings.")

    with _patch_claude(side_effect=capture_create):
        await worker.do_own_tasks()

    assert len(captured_messages) >= 1
    prompt_text = captured_messages[0]
    # Title and description present
    assert "Role Task" in prompt_text or "Do the role thing" in prompt_text
    # No "Prior output" or "feedback" section
    assert "Prior output" not in prompt_text
    assert "feedback" not in prompt_text.lower()


# ---------------------------------------------------------------------------
# Re-execution prompt includes prior doc + feedback comments
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_re_execution_prompt_includes_prior_doc_and_feedback(tmp_path):
    """Re-execution LLM prompt includes prior document content + feedback."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(
        mgr, task_id, goal_id, "in-progress", "researcher", assigned_to="worker-1"
    )
    await _insert_document(mgr, task_id, "Draft research content here.", version=1)

    # Insert a feedback comment
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO task_comments (id, task_id, agent_id, comment_type, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (_uuid(), task_id, "reviewer-1", "feedback", "Needs more citations.", _now_iso()),
        )
        await db.commit()
    finally:
        await db.close()

    worker = _make_worker(mgr)
    captured_messages = []

    async def capture_create(prompt, **kwargs):
        captured_messages.append(prompt)
        return ClaudeResult(text="Revised research with citations.")

    with _patch_claude(side_effect=capture_create):
        await worker.do_own_tasks()

    assert len(captured_messages) >= 1
    prompt_text = captured_messages[0]
    assert "Draft research content here." in prompt_text
    assert "Needs more citations." in prompt_text


# ---------------------------------------------------------------------------
# Full execution cycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_execution_cycle(tmp_path):
    """Document inserted, progress comment posted, task moves to peer_review."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "todo", "researcher")
    await _insert_review(mgr, task_id, "writer-1", "pending")
    await _insert_review(mgr, task_id, "strategist-1", "pending")

    worker = _make_worker(mgr)
    with _patch_claude(text="Complete research output."):
        await worker.do_own_tasks()

    db = await mgr.open_read()
    try:
        async with db.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)) as cur:
            task_row = await cur.fetchone()
        async with db.execute(
            "SELECT content FROM documents WHERE task_id = ?", (task_id,)
        ) as cur:
            docs = await cur.fetchall()
        async with db.execute(
            "SELECT comment_type FROM task_comments WHERE task_id = ?", (task_id,)
        ) as cur:
            comments = await cur.fetchall()
    finally:
        await db.close()

    assert task_row["status"] == "peer_review"
    assert len(docs) >= 1
    assert any(c["comment_type"] == "progress" for c in comments)


# ---------------------------------------------------------------------------
# Document version increments on re-submission
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_document_version_increments_on_resubmission(tmp_path):
    """Version = MAX(prior) + 1 on each re-submission."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(
        mgr, task_id, goal_id, "in-progress", "researcher", assigned_to="worker-1"
    )
    # Prior document at version 1
    await _insert_document(mgr, task_id, "Version 1 content.", version=1)

    worker = _make_worker(mgr)
    with _patch_claude(text="Version 2 improved content."):
        await worker.do_own_tasks()

    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT version FROM documents WHERE task_id = ? ORDER BY version DESC", (task_id,)
        ) as cur:
            docs = await cur.fetchall()
    finally:
        await db.close()

    versions = [d["version"] for d in docs]
    assert 2 in versions
    assert 1 in versions


# ---------------------------------------------------------------------------
# _fetch_pending_reviews returns correct task_ids
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_pending_reviews_filters_by_reviewer_and_status(tmp_path):
    """_fetch_pending_reviews returns tasks where this agent is pending reviewer."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_a = _uuid()
    task_b = _uuid()
    task_c = _uuid()
    await _insert_goal(mgr, goal_id)
    # task_a: worker-1 is pending reviewer, in peer_review
    await _insert_task_with_role(mgr, task_a, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_a, "worker-1", "pending")
    # task_b: worker-1 has already approved — should not appear
    await _insert_task_with_role(mgr, task_b, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_b, "worker-1", "approved")
    # task_c: worker-1 is not a reviewer at all
    await _insert_task_with_role(mgr, task_c, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_c, "other-worker", "pending")

    worker = _make_worker(mgr)
    task_ids = await worker._fetch_pending_reviews()

    assert task_a in task_ids
    assert task_b not in task_ids
    assert task_c not in task_ids


# ---------------------------------------------------------------------------
# Peer review always uses sonnet (regardless of agent tier)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_peer_review_uses_sonnet_model(tmp_path):
    """Review `claude -p` call always uses sonnet regardless of agent config."""
    from runtime.worker import ReviewDecision

    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_id, "worker-1", "pending")
    await _insert_document(mgr, task_id, "The document to review.", version=1)

    # Worker configured as haiku tier — review must still use sonnet
    worker = _make_worker(mgr, agent_id="worker-1", agent_role="researcher")
    decision = ReviewDecision(decision="approve", feedback="Well researched and clearly written.")

    captured_models = []

    async def capture_review(prompt, **kwargs):
        captured_models.append(kwargs.get("model", ""))
        return ClaudeResult(text="", structured=decision.model_dump())

    with _patch_claude(side_effect=capture_review):
        await worker.do_peer_reviews()

    assert len(captured_models) >= 1
    assert all("sonnet" in m for m in captured_models)


# ---------------------------------------------------------------------------
# Review asks for ReviewDecision's JSON schema with read-only tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_requests_schema_with_read_only_tools(tmp_path):
    """Review run passes ReviewDecision's schema and only read-only tools, in the workspace."""
    from runtime.worker import ReviewDecision

    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_id, "worker-1", "pending")
    await _insert_document(mgr, task_id, "Solid document for review.", version=1)

    worker = _make_worker(mgr)
    decision = ReviewDecision(
        decision="reject",
        feedback="Missing key citations. Required: add at least 3 primary sources.",
        required_changes="Add 3 primary source citations in the findings section.",
    )

    with _patch_claude(structured=decision.model_dump()) as mock_claude:
        await worker.do_peer_reviews()

    mock_claude.assert_called_once()
    call_kwargs = mock_claude.call_args.kwargs
    assert call_kwargs["json_schema"] == ReviewDecision.model_json_schema()
    assert set(call_kwargs["tools"]) == {"Read", "Glob", "Grep"}
    assert call_kwargs["cwd"] == worker._config.workspace_dir


# ---------------------------------------------------------------------------
# After review: task_comment inserted + task_reviews row updated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_posts_comment_and_updates_review_row(tmp_path):
    """Feedback task_comment inserted AND task_reviews row updated to decision."""
    from runtime.worker import ReviewDecision

    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_id, "worker-1", "pending")
    await _insert_document(mgr, task_id, "The document content to review.", version=1)

    worker = _make_worker(mgr)
    decision = ReviewDecision(
        decision="approve",
        feedback="Clear, thorough, and well-structured. No changes needed.",
    )

    with _patch_claude(structured=decision.model_dump()):
        await worker.do_peer_reviews()

    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT comment_type, content FROM task_comments WHERE task_id = ?", (task_id,)
        ) as cur:
            comments = await cur.fetchall()
        async with db.execute(
            "SELECT status FROM task_reviews WHERE task_id = ? AND reviewer_id = 'worker-1'",
            (task_id,),
        ) as cur:
            review_row = await cur.fetchone()
    finally:
        await db.close()

    assert any(c["comment_type"] == "feedback" for c in comments)
    assert review_row["status"] == "approved"


# ---------------------------------------------------------------------------
# Peer review prompt does NOT include prior reviewer comments
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_peer_review_prompt_excludes_prior_reviewer_comments(tmp_path):
    """Review prompt contains task + doc only — no prior reviewer comments."""
    from runtime.worker import ReviewDecision

    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_id, "worker-1", "pending")
    await _insert_document(mgr, task_id, "Document being reviewed.", version=1)

    # Add a prior reviewer comment that must NOT appear in the new review prompt
    db = await mgr.open_write()
    try:
        await db.execute(
            "INSERT INTO task_comments (id, task_id, agent_id, comment_type, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                _uuid(),
                task_id,
                "other-reviewer",
                "feedback",
                "PRIOR REVIEWER COMMENT: should not appear",
                _now_iso(),
            ),
        )
        await db.commit()
    finally:
        await db.close()

    worker = _make_worker(mgr)
    captured_messages = []

    async def capture_review(prompt, **kwargs):
        captured_messages.append(prompt)
        decision = ReviewDecision(decision="approve", feedback="Good work, independent evaluation.")
        return ClaudeResult(text="", structured=decision.model_dump())

    with _patch_claude(side_effect=capture_review):
        await worker.do_peer_reviews()

    assert len(captured_messages) >= 1
    prompt_text = captured_messages[0]
    assert "PRIOR REVIEWER COMMENT" not in prompt_text


# ---------------------------------------------------------------------------
# Review skips gracefully when task has no document
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_review_skips_when_no_document(tmp_path):
    """do_peer_reviews logs warning and skips tasks without a document (no crash)."""

    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_id, "worker-1", "pending")
    # No document inserted — task has no document yet

    worker = _make_worker(mgr)
    # Should complete without raising
    await worker.do_peer_reviews()

    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT status FROM task_reviews WHERE task_id = ? AND reviewer_id = 'worker-1'",
            (task_id,),
        ) as cur:
            review_row = await cur.fetchone()
    finally:
        await db.close()
    # Review row must remain pending (no decision made without a document)
    assert review_row["status"] == "pending"


# ---------------------------------------------------------------------------
# No tasks available — do_own_tasks returns without error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_tasks_available_returns_cleanly(tmp_path):
    """do_own_tasks with empty todo queue returns without error or claims."""
    mgr = await _make_db(tmp_path)
    # Empty DB — no goals, no tasks

    worker = _make_worker(mgr)
    # Must not raise
    await worker.do_own_tasks()

    db = await mgr.open_read()
    try:
        async with db.execute("SELECT COUNT(*) AS cnt FROM tasks") as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    assert row["cnt"] == 0


# ---------------------------------------------------------------------------
# `claude -p` execution arguments and failure handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execution_passes_tier_tools_workspace_and_evidence_prompt(tmp_path):
    """Execution maps model_tier to a --model alias, passes claude_tools, runs in the workspace."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "todo", "researcher")

    worker = _make_worker(mgr)
    worker._config.claude_tools = ["Read", "Bash"]
    worker._config.system_prompt = "You are the researcher."

    with _patch_claude(text="Done.\n\nEvidence: not run") as mock_claude:
        await worker.do_own_tasks()

    kwargs = mock_claude.call_args.kwargs
    assert kwargs["model"] == "haiku"
    assert kwargs["tools"] == ["Read", "Bash"]
    assert kwargs["cwd"] == worker._config.workspace_dir
    assert kwargs["cwd"].is_dir()
    assert kwargs["system_prompt"].startswith("You are the researcher.")
    assert "Evidence" in kwargs["system_prompt"]


@pytest.mark.asyncio
async def test_execution_failure_leaves_task_in_progress(tmp_path):
    """A failed `claude -p` run stores no document and leaves the task in-progress."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(
        mgr, task_id, goal_id, "in-progress", "researcher", assigned_to="worker-1"
    )

    worker = _make_worker(mgr)
    with _patch_claude(side_effect=ClaudeCLIError("claude timed out after 900s")):
        await worker.do_own_tasks()

    db = await mgr.open_read()
    try:
        async with db.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)) as cur:
            row = await cur.fetchone()
        async with db.execute("SELECT COUNT(*) AS n FROM documents WHERE task_id = ?", (task_id,)) as cur:
            docs = await cur.fetchone()
    finally:
        await db.close()
    assert row["status"] == "in-progress"
    assert docs["n"] == 0


@pytest.mark.asyncio
async def test_execution_empty_output_leaves_task_in_progress(tmp_path):
    """Whitespace-only output is not stored as a document."""
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(
        mgr, task_id, goal_id, "in-progress", "researcher", assigned_to="worker-1"
    )

    worker = _make_worker(mgr)
    with _patch_claude(text="   \n"):
        await worker.do_own_tasks()

    db = await mgr.open_read()
    try:
        async with db.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    assert row["status"] == "in-progress"


async def _review_status_after(tmp_path, **claude_kwargs) -> str:
    mgr = await _make_db(tmp_path)
    goal_id = _uuid()
    task_id = _uuid()
    await _insert_goal(mgr, goal_id)
    await _insert_task_with_role(mgr, task_id, goal_id, "peer_review", "writer")
    await _insert_review(mgr, task_id, "worker-1", "pending")
    await _insert_document(mgr, task_id, "Work.", version=1)

    worker = _make_worker(mgr)
    with _patch_claude(**claude_kwargs):
        await worker.do_peer_reviews()

    db = await mgr.open_read()
    try:
        async with db.execute(
            "SELECT status FROM task_reviews WHERE task_id = ? AND reviewer_id = 'worker-1'",
            (task_id,),
        ) as cur:
            row = await cur.fetchone()
    finally:
        await db.close()
    return row["status"]


@pytest.mark.asyncio
async def test_review_failure_leaves_review_pending(tmp_path):
    """A failed review run makes no decision."""
    status = await _review_status_after(tmp_path, side_effect=ClaudeCLIError("boom"))
    assert status == "pending"


@pytest.mark.asyncio
async def test_review_invalid_output_leaves_review_pending(tmp_path):
    """Output that doesn't match ReviewDecision makes no decision."""
    status = await _review_status_after(tmp_path, structured={"decision": "maybe"})
    assert status == "pending"


@pytest.mark.asyncio
async def test_review_falls_back_to_json_text(tmp_path):
    """With no structured_output, the result text is parsed as ReviewDecision JSON."""
    text = json.dumps({"decision": "approve", "feedback": "Ran the tests. All pass."})
    status = await _review_status_after(tmp_path, text=text)
    assert status == "approved"


@pytest.mark.asyncio
async def test_review_non_json_text_leaves_review_pending(tmp_path):
    """Prose instead of JSON makes no decision."""
    status = await _review_status_after(tmp_path, text="Looks good to me.")
    assert status == "pending"
