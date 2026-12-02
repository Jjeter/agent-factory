import pytest


def test_render_agent_yaml():
    import factory.generator as gen
    import factory.models as models
    role = models.RoleSpec(
        name="researcher",
        responsibilities=["research"],
        personality_system_prompt="You research.",
        tool_allowlist=[],
    )
    result = gen.render_agent_yaml(role, {"db_path": "/data/cluster.db"})
    assert "agent_id" in result
    assert "researcher" in result


def test_render_docker_compose():
    import factory.generator as gen
    import factory.models as models
    roles = [
        models.RoleSpec(
            name="writer",
            responsibilities=["write"],
            personality_system_prompt="You write.",
            tool_allowlist=[],
        )
    ]
    result = gen.render_docker_compose("test-cluster", roles)
    assert "services:" in result
    assert "writer" in result


def test_render_cluster_yaml():
    import factory.generator as gen
    import factory.models as models
    result = gen.render_cluster_yaml("test-cluster", "Build a thing", [])
    import yaml
    loaded = yaml.safe_load(result)
    assert loaded["cluster_name"] == "test-cluster"


def test_launch_sh_fails_without_key():
    import factory.generator as gen
    script = gen.render_launch_sh("test-cluster")
    assert "ANTHROPIC_API_KEY" in script
    assert "exit 1" in script


def test_copy_runtime(tmp_path):
    import factory.generator as gen
    gen.copy_runtime(tmp_path)
    assert (tmp_path / "runtime" / "__init__.py").exists()
