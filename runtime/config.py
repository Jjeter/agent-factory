"""Agent configuration model loaded from agents/*.yaml config files."""
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml

# Jitter used when a config doesn't set one; capped at half the interval (see _check_jitter)
DEFAULT_JITTER_SECONDS = 30.0


class AgentConfig(BaseModel):
    """Typed configuration for a single agent, parsed from its YAML config file.

    Accepts both ``role`` and ``agent_role`` for the agent's role field, and
    both ``db_path`` (str) and ``state_dir`` (Path) for storage locations.
    This allows test helpers and YAML files to use either naming convention.
    """

    model_config = ConfigDict(use_enum_values=True, populate_by_name=True)

    agent_id: str
    # Primary field name for heartbeat internals; also accepts 'role' via validator
    agent_role: str = Field(default="")
    # Kept for YAML round-trip and test_config.py compatibility
    role: str = Field(default="")
    interval_seconds: float = Field(default=600.0, ge=0.01)
    stagger_offset_seconds: float = Field(default=0.0, ge=0.0)
    # Each sleep is interval_seconds ± jitter_seconds. Must be below interval_seconds, or sleeps
    # clamp to 0 and the agent ticks back to back. Unset: min(30, interval_seconds / 2).
    jitter_seconds: float = Field(default=DEFAULT_JITTER_SECONDS, ge=0.0)
    # Where the agent keeps its <agent_id>.json state file; None means the package's
    # runtime/state/ (heartbeat.STATE_DIR). Give each cluster its own.
    state_dir: Optional[Path] = Field(default=None)
    # Optional DB path for direct construction in tests/heartbeat
    db_path: Optional[str] = Field(default=None)
    # WorkerAgent role-specific fields (populated from role YAML overlay)
    system_prompt: str = Field(default="")
    # Python package names (stdlib or PyPI) the role needs; the factory writes them into the
    # generated requirements.txt. Not Claude Code tool names — those are in claude_tools.
    tool_allowlist: list[str] = Field(default_factory=list)
    # Claude Code built-in tools a worker's `claude -p` process may use (--tools/--allowedTools).
    # It must name every built-in the role needs, ToolSearch included.
    claude_tools: list[str] = Field(
        default_factory=lambda: ["Read", "Write", "Edit", "Glob", "Grep", "Bash"]
    )
    # Directory a worker's `claude -p` process runs in; its file tools are confined to it.
    workspace_dir: Path = Field(default=Path("workspace"))

    @model_validator(mode="before")
    @classmethod
    def _normalize_role_fields(cls, data: dict) -> dict:
        """Accept 'role' or 'agent_role' interchangeably.

        Whichever is provided, both fields are set to the same value so that
        callers can use either ``config.role`` or ``config.agent_role``.
        """
        if isinstance(data, dict):
            role = data.get("role", "")
            agent_role = data.get("agent_role", "")
            resolved = agent_role or role
            data = {**data, "role": resolved, "agent_role": resolved}
        return data

    @model_validator(mode="after")
    def _check_jitter(self) -> "AgentConfig":
        """Keep jitter below the interval so interval ± jitter never clamps to a zero sleep.

        An explicit jitter_seconds >= interval_seconds is an error; an unset one defaults to
        min(DEFAULT_JITTER_SECONDS, interval_seconds / 2).
        """
        if "jitter_seconds" not in self.model_fields_set:
            self.jitter_seconds = min(DEFAULT_JITTER_SECONDS, self.interval_seconds / 2)
        elif self.jitter_seconds >= self.interval_seconds:
            raise ValueError(
                f"jitter_seconds ({self.jitter_seconds}) must be less than "
                f"interval_seconds ({self.interval_seconds})"
            )
        return self


def load_agent_config_dict(path: Path, cluster_config_path: Path | None = None) -> dict:
    """Return the merged, unvalidated config dict: cluster YAML first, role YAML on top.

    Raises FileNotFoundError if either file is missing.
    """
    raw: dict = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if cluster_config_path is None:
        return raw
    cluster_raw: dict = yaml.safe_load(cluster_config_path.read_text(encoding="utf-8")) or {}
    return {**cluster_raw, **raw}


def load_agent_config(
    path: Path, cluster_config_path: Path | None = None
) -> AgentConfig:
    """Load and validate an AgentConfig from a YAML file.

    When ``cluster_config_path`` is provided the cluster YAML is loaded first as a
    base dict, then the role YAML is merged on top (role values win on conflict).
    This allows shared cluster settings (db_path, interval_seconds, jitter_seconds)
    to be inherited by each role YAML without repetition.

    Args:
        path: Path to the role-specific YAML file (required).
        cluster_config_path: Optional path to the cluster base YAML file.
            When provided, merged as ``{**cluster_raw, **role_raw}`` so role keys
            override cluster keys.

    Raises:
        FileNotFoundError: If path or cluster_config_path does not exist.
        pydantic.ValidationError: If required fields are missing or invalid.
    """
    return AgentConfig.model_validate(load_agent_config_dict(path, cluster_config_path))
