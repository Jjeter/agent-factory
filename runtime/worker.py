"""WorkerAgent — role-based task execution agent for Agent Factory.

Subclasses BaseAgent, overriding do_peer_reviews() and do_own_tasks().
All heartbeat loop, stagger, state file, and DB status machinery is inherited.

Worker exclusive responsibilities:
1. Resume-first task claiming: check in-progress before claiming from todo
2. Role-based task claiming: only claim tasks whose assigned_role matches agent_role
3. Atomic claim guard: detect lost race via UPDATE rowcount=0
4. Task execution: headless `claude -p` run in the workspace, document insertion,
   progress comment, peer_review transition
5. Peer review: independent review context (no prior reviewer comments), read-only
   `claude -p` run that can check the workspace

LLM calls go through runtime.claude_cli, which runs the Claude Code binary on the
owner's subscription login with containment flags (see that module).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Literal

import pydantic

from runtime.claude_cli import ClaudeCLIError, run_claude
from runtime.config import AgentConfig
from runtime.heartbeat import BaseAgent
from runtime.models import _now_iso, _uuid
from runtime.notifier import Notifier

logger = logging.getLogger(__name__)

# Model tier → `claude --model` alias (the CLI resolves each to the current model)
MODEL_MAP: dict[str, str] = {
    "haiku": "haiku",
    "sonnet": "sonnet",
    "opus": "opus",
}

# Peer review always uses Sonnet regardless of agent's configured tier
_REVIEW_MODEL = "sonnet"

# Reviewers may inspect the workspace but not change it
_REVIEW_TOOLS: list[str] = ["Read", "Glob", "Grep"]

_DEFAULT_SYSTEM_PROMPT = "You are a helpful AI assistant completing assigned tasks."

_EVIDENCE_INSTRUCTIONS = (
    "Work in the current directory; it is this cluster's shared workspace. "
    "If the task produces code, write it to files here and run it or its tests. "
    "End your reply with a section headed 'Evidence' that lists the files you changed, "
    "the commands you ran, and their output. If you ran nothing, write 'Evidence: not run' "
    "and say why."
)

_REVIEW_SYSTEM_PROMPT = (
    "You are a peer reviewer. Evaluate the work objectively. "
    "Write a minimum of 2 sentences with specific observations. "
    "The current directory is the workspace the author worked in; read the files it names "
    "to check its claims. Judge the 'Evidence' section: if the work makes claims about code "
    "or tests, approve only when the evidence shows they ran and passed, and say what you "
    "checked. Only reject if there are substantive quality issues or the evidence does not "
    "support the claims."
)


# ---------------------------------------------------------------------------
# Structured output models
# ---------------------------------------------------------------------------


class ReviewDecision(pydantic.BaseModel):
    """Structured output for peer review LLM calls."""

    decision: Literal["approve", "reject"]
    feedback: str
    required_changes: str | None = None


def _structured_or_json(result: Any) -> Any:
    """Return a run's structured output, falling back to parsing its text as JSON."""
    if result.structured is not None:
        return result.structured
    try:
        return json.loads(result.text)
    except json.JSONDecodeError as exc:
        raise ClaudeCLIError(f"review output is not JSON: {result.text[:200]!r}") from exc


# ---------------------------------------------------------------------------
# WorkerAgent
# ---------------------------------------------------------------------------


class WorkerAgent(BaseAgent):
    """Worker agent — claims and executes role-based tasks.

    Overrides do_peer_reviews() and do_own_tasks() from BaseAgent:
    do_own_tasks claims (resuming first) and executes tasks with versioned output;
    do_peer_reviews runs an LLM-based independent review.
    """

    def __init__(self, config: AgentConfig, notifier: Notifier | None = None) -> None:
        super().__init__(config, notifier)
        self._resumed_task_id: str | None = None

    # ── Public overrides ───────────────────────────────────────────────────

    async def do_peer_reviews(self) -> None:
        """Fetch pending reviews for this agent and process each one."""
        pending = await self._fetch_pending_reviews()
        for task_id in pending:
            await self._perform_review(task_id)

    async def do_own_tasks(self) -> None:
        """Resume-first task claiming: crash recovery first, then in-progress, then todo."""
        # Crash recovery: try to resume prior task if state file recorded one
        if self._resumed_task_id is not None:
            task = await self._fetch_task_if_still_mine(self._resumed_task_id)
            self._resumed_task_id = None  # Clear after first tick regardless of outcome
            if task is not None:
                self._current_task_id = task["id"]
                await self._execute_task(task)
                self._current_task_id = None
                return

        # Normal claiming (resume-first via DB query, then todo claiming)
        task = await self._fetch_in_progress_task()
        if task is None:
            task = await self._try_claim_task()
        if task is None:
            return
        self._current_task_id = task["id"]
        await self._execute_task(task)
        self._current_task_id = None

    # ── Task claiming helpers ──────────────────────────────────────────────

    async def _fetch_in_progress_task(self) -> Any:
        """Return the in-progress task assigned to this agent, or None."""
        db = await self._db.open_read()
        try:
            async with db.execute(
                "SELECT id, title, description, model_tier FROM tasks "
                "WHERE assigned_to = ? AND status = 'in-progress'",
                (self._config.agent_id,),
            ) as cur:
                return await cur.fetchone()
        finally:
            await db.close()

    async def _fetch_task_if_still_mine(self, task_id: str) -> Any:
        """Return task row if it is still in-progress and assigned to this agent, else None.

        RESEARCH.md Pitfall 5: always re-query DB — state file may be stale.
        """
        db = await self._db.open_read()
        try:
            async with db.execute(
                "SELECT id, title, description, model_tier FROM tasks "
                "WHERE id = ? AND assigned_to = ? AND status = 'in-progress'",
                (task_id, self._config.agent_id),
            ) as cur:
                return await cur.fetchone()
        finally:
            await db.close()

    async def _try_claim_task(self) -> Any:
        """Claim the highest-priority todo task for this agent's role.

        Returns the claimed task row, or None if no tasks available or race was lost.
        Uses an atomic UPDATE with rowcount check to prevent double-claiming when
        two workers with the same role run concurrently.
        """
        db = await self._db.open_read()
        try:
            async with db.execute(
                "SELECT id, title, description, model_tier FROM tasks "
                "WHERE assigned_role = ? AND status = 'todo' ORDER BY priority DESC LIMIT 1",
                (self._config.agent_role,),
            ) as cur:
                candidate = await cur.fetchone()
        finally:
            await db.close()

        if candidate is None:
            return None

        now = _now_iso()
        db = await self._db.open_write()
        try:
            cur = await db.execute(
                "UPDATE tasks SET status = 'in-progress', assigned_to = ?, updated_at = ? "
                "WHERE id = ? AND status = 'todo'",
                (self._config.agent_id, now, candidate["id"]),
            )
            if cur.rowcount == 0:
                # Lost race — another worker claimed first
                await db.commit()
                return None
            await db.execute(
                "INSERT INTO activity_log (id, agent_id, task_id, action, details, created_at) "
                "VALUES (?, ?, ?, 'task_claimed', ?, ?)",
                (
                    _uuid(),
                    self._config.agent_id,
                    candidate["id"],
                    json.dumps({"title": candidate["title"]}),
                    now,
                ),
            )
            await db.commit()
        finally:
            await db.close()

        logger.info(
            "Worker %s claimed task %s (%s)",
            self._config.agent_id,
            candidate["id"],
            candidate["title"],
        )
        return candidate

    # ── Task execution ─────────────────────────────────────────────────────

    async def _execute_task(self, task: Any) -> None:
        """Execute a task: run `claude -p`, insert document, post progress comment, submit for peer review.

        Conditional prompt:
        - First execution (no prior document): title + description only
        - Re-execution (prior doc + feedback exists): includes prior output and feedback

        If the run fails, the task stays in-progress and is retried on a later tick.
        """
        task_id = task["id"]
        now = _now_iso()
        model = MODEL_MAP.get(task["model_tier"], MODEL_MAP["haiku"])

        # Fetch prior document and feedback (for re-execution prompt)
        prior_doc, feedback_comments = await self._fetch_prior_context(task_id)

        # Build prompt: first execution vs re-execution
        if prior_doc is None:
            prompt = f"Task: {task['title']}\n\nDescription: {task['description']}"
        else:
            feedback_text = "\n".join(
                f"- {c['content']}" for c in feedback_comments
            )
            prompt = (
                f"Task: {task['title']}\n\n"
                f"Description: {task['description']}\n\n"
                f"Prior output:\n{prior_doc['content']}\n\n"
                f"Feedback to address:\n{feedback_text}"
            )

        system_prompt = (
            f"{self._config.system_prompt or _DEFAULT_SYSTEM_PROMPT}\n\n{_EVIDENCE_INSTRUCTIONS}"
        )
        workspace = self._workspace()
        try:
            result = await run_claude(
                prompt,
                model=model,
                tools=self._config.claude_tools,
                cwd=workspace,
                system_prompt=system_prompt,
            )
        except ClaudeCLIError as exc:
            logger.warning(
                "Agent %s: claude run failed for task %s, leaving it in-progress: %s",
                self._config.agent_id,
                task_id,
                exc,
            )
            return

        content = result.text
        if not content.strip():
            logger.warning(
                "Agent %s: claude returned empty output — skipping task %s",
                self._config.agent_id,
                task_id,
            )
            return

        # Compute next document version
        next_version = 1 if prior_doc is None else (prior_doc["version"] + 1)

        db = await self._db.open_write()
        try:
            await db.execute(
                "INSERT INTO documents (id, task_id, title, content, version, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (_uuid(), task_id, task["title"], content, next_version, self._config.agent_id, now),
            )
            await db.execute(
                "INSERT INTO task_comments (id, task_id, agent_id, comment_type, content, created_at) "
                "VALUES (?, ?, ?, 'progress', ?, ?)",
                (
                    _uuid(),
                    task_id,
                    self._config.agent_id,
                    "Task completed. Submitted for peer review.",
                    now,
                ),
            )
            await db.execute(
                "UPDATE tasks SET status = 'peer_review', updated_at = ? WHERE id = ?",
                (now, task_id),
            )
            await db.execute(
                "INSERT INTO activity_log (id, agent_id, task_id, action, details, created_at) "
                "VALUES (?, ?, ?, 'task_submitted', ?, ?)",
                (
                    _uuid(),
                    self._config.agent_id,
                    task_id,
                    json.dumps({"version": next_version}),
                    now,
                ),
            )
            await db.commit()
        finally:
            await db.close()

        logger.info(
            "Worker %s submitted task %s for peer review (version %d)",
            self._config.agent_id,
            task_id,
            next_version,
        )

    def _workspace(self) -> Path:
        """Return the workspace directory, creating it if needed."""
        workspace = Path(self._config.workspace_dir)
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    async def _fetch_prior_context(self, task_id: str) -> tuple[Any, list[Any]]:
        """Fetch the most recent document and feedback comments for a task.

        Returns (latest_doc_row_or_None, list_of_feedback_comment_rows).
        """
        db = await self._db.open_read()
        try:
            async with db.execute(
                "SELECT id, content, version FROM documents "
                "WHERE task_id = ? ORDER BY version DESC LIMIT 1",
                (task_id,),
            ) as cur:
                prior_doc = await cur.fetchone()

            feedback: list[Any] = []
            if prior_doc is not None:
                async with db.execute(
                    "SELECT content FROM task_comments "
                    "WHERE task_id = ? AND comment_type = 'feedback' "
                    "ORDER BY created_at ASC",
                    (task_id,),
                ) as cur:
                    feedback = await cur.fetchall()
        finally:
            await db.close()

        return prior_doc, feedback

    # ── Peer review helpers ────────────────────

    async def _fetch_pending_reviews(self) -> list[str]:
        """Return task_ids where this agent is a pending reviewer.

        Filters: reviewer_id = agent_id AND task_reviews.status = 'pending'
        AND tasks.status = 'peer_review'.
        """
        db = await self._db.open_read()
        try:
            async with db.execute(
                "SELECT tr.task_id FROM task_reviews tr "
                "JOIN tasks t ON t.id = tr.task_id "
                "WHERE tr.reviewer_id = ? AND tr.status = 'pending' AND t.status = 'peer_review'",
                (self._config.agent_id,),
            ) as cur:
                rows = await cur.fetchall()
        finally:
            await db.close()
        return [row["task_id"] for row in rows]

    async def _perform_review(self, task_id: str) -> None:
        """Perform an independent peer review for the given task.

        Fetches task details and latest document (no prior reviewer comments —
        independence requirement). Calls the LLM (always Sonnet), posts a
        feedback comment, and updates the task_reviews row.
        """
        db = await self._db.open_read()
        try:
            async with db.execute(
                "SELECT id, title, description FROM tasks WHERE id = ?", (task_id,)
            ) as cur:
                task_row = await cur.fetchone()
            async with db.execute(
                "SELECT content FROM documents WHERE task_id = ? ORDER BY version DESC LIMIT 1",
                (task_id,),
            ) as cur:
                doc_row = await cur.fetchone()
        finally:
            await db.close()

        if doc_row is None:
            logger.warning("Skipping review for task %s — no document found", task_id)
            return

        prompt = (
            f"Task: {task_row['title']}\n\nDescription: {task_row['description']}\n\n"
            f"--- Work to review ---\n{doc_row['content']}"
        )
        try:
            result = await run_claude(
                prompt,
                model=_REVIEW_MODEL,
                tools=_REVIEW_TOOLS,
                cwd=self._workspace(),
                system_prompt=_REVIEW_SYSTEM_PROMPT,
                json_schema=ReviewDecision.model_json_schema(),
            )
            decision = ReviewDecision.model_validate(_structured_or_json(result))
        except (ClaudeCLIError, pydantic.ValidationError) as exc:
            logger.warning(
                "Agent %s: review of task %s failed, leaving it pending: %s",
                self._config.agent_id,
                task_id,
                exc,
            )
            return

        feedback_content = decision.feedback
        if decision.decision == "reject" and decision.required_changes:
            feedback_content = f"{decision.feedback}\n\nRequired changes: {decision.required_changes}"

        decision_status = {"approve": "approved", "reject": "rejected"}[decision.decision]

        now = _now_iso()
        db = await self._db.open_write()
        try:
            await db.execute(
                "INSERT INTO task_comments (id, task_id, agent_id, comment_type, content, created_at) "
                "VALUES (?, ?, ?, 'feedback', ?, ?)",
                (_uuid(), task_id, self._config.agent_id, feedback_content, now),
            )
            await db.execute(
                "UPDATE task_reviews SET status = ? WHERE task_id = ? AND reviewer_id = ?",
                (decision_status, task_id, self._config.agent_id),
            )
            await db.execute(
                "INSERT INTO activity_log (id, agent_id, task_id, action, details, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _uuid(),
                    self._config.agent_id,
                    task_id,
                    f"review_{decision.decision}d",
                    json.dumps({"decision": decision.decision}),
                    now,
                ),
            )
            await db.commit()
        finally:
            await db.close()

        logger.info(
            "Worker %s reviewed task %s: %s",
            self._config.agent_id,
            task_id,
            decision_status,
        )
