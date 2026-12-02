"""Tests for runtime.config — AgentConfig and load_agent_config."""
import pytest


def test_interval_ge_constraint():
    """AgentConfig rejects interval_seconds below 0.01, accepts 0.01."""
    import runtime.config as config_mod
    AgentConfig = config_mod.AgentConfig
    import pydantic

    # Values below minimum should raise ValidationError
    with pytest.raises(pydantic.ValidationError):
        AgentConfig(
            agent_id="a",
            role="worker",
            interval_seconds=0.005,
        )

    # Minimum boundary value should succeed
    cfg = AgentConfig(
        agent_id="a",
        role="worker",
        interval_seconds=0.01,
    )
    assert cfg.interval_seconds == 0.01


def test_load_agent_config(tmp_path):
    """load_agent_config reads a YAML file and returns an AgentConfig."""
    import runtime.config as config_mod
    AgentConfig = config_mod.AgentConfig
    load_agent_config = config_mod.load_agent_config

    yaml_file = tmp_path / "agent.yaml"
    yaml_file.write_text(
        "agent_id: test-agent\nrole: worker\n"
    )

    result = load_agent_config(yaml_file)

    assert isinstance(result, AgentConfig)
    assert result.agent_id == "test-agent"
    assert result.role == "worker"


def test_agent_config_system_prompt_and_tool_allowlist():
    """AgentConfig accepts system_prompt (str) and tool_allowlist (list[str]) fields."""
    import runtime.config as config_mod
    AgentConfig = config_mod.AgentConfig

    cfg = AgentConfig(
        agent_id="researcher-1",
        role="researcher",
        system_prompt="You are a researcher. Produce detailed findings.",
        tool_allowlist=["tool_a", "tool_b"],
    )
    assert cfg.system_prompt == "You are a researcher. Produce detailed findings."
    assert cfg.tool_allowlist == ["tool_a", "tool_b"]


def test_load_agent_config_merge(tmp_path):
    """load_agent_config merges cluster.yaml base with role YAML overlay."""
    import runtime.config as config_mod
    load_agent_config = config_mod.load_agent_config

    cluster_path = tmp_path / "cluster.yaml"
    cluster_path.write_text(
        "db_path: /shared/cluster.db\ninterval_seconds: 300.0\njitter_seconds: 15.0\n"
    )
    role_path = tmp_path / "researcher.yaml"
    role_path.write_text(
        "agent_id: researcher-1\nagent_role: researcher\n"
        "system_prompt: You are a researcher.\n"
        "tool_allowlist: []\n"
    )

    cfg = load_agent_config(role_path, cluster_config_path=cluster_path)

    # Role fields take priority
    assert cfg.agent_id == "researcher-1"
    assert cfg.system_prompt == "You are a researcher."
    # Cluster defaults merged in
    assert cfg.db_path == "/shared/cluster.db"
    assert cfg.interval_seconds == 300.0
