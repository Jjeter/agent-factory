"""Tests for factory.pipeline: role decomposition, fit check and enrichment.

Each stage runs through runtime.claude_cli.run_claude_structured, patched here.
"""
from unittest.mock import AsyncMock, patch

import factory.models as models
import factory.pipeline as pipeline


def _role(name: str, responsibility: str = "work") -> models.RoleSpec:
    return models.RoleSpec(
        name=name,
        responsibilities=[responsibility],
        personality_system_prompt="p",
        tool_allowlist=[],
    )


def _patch_run(**kwargs):
    return patch("factory.pipeline.run_claude_structured", new=AsyncMock(**kwargs))


async def test_pipeline_produces_roles():
    result_roles = models.RolesResult(roles=[_role("researcher"), _role("writer")])
    with _patch_run(return_value=result_roles) as mock_run:
        result = await pipeline.decompose_roles("Build a thing")
    assert {"researcher", "writer"} <= {r.name for r in result.roles}
    args, kwargs = mock_run.call_args
    assert "Build a thing" in args[0]
    assert args[1] is models.RolesResult
    assert kwargs["model"] == "haiku"


async def test_structural_roles_present():
    with _patch_run(return_value=models.RolesResult(roles=[_role("analyst")])):
        roles = await pipeline.decompose_roles("Build a thing")
    role_names = [r.name for r in roles.roles]
    assert role_names[0] == "boss"
    assert role_names[-1] == "critic"
    assert "analyst" in role_names


async def test_structural_roles_not_duplicated():
    existing = models.RolesResult(roles=[_role("boss"), _role("analyst"), _role("critic")])
    with _patch_run(return_value=existing):
        roles = await pipeline.decompose_roles("Build a thing")
    names = [r.name for r in roles.roles]
    assert names.count("boss") == 1
    assert names.count("critic") == 1


async def test_fit_check_returns_result_and_sends_roles():
    verdict = models.FitCheckResult(passed=False, failing_role="researcher", reason="too broad")
    with _patch_run(return_value=verdict) as mock_run:
        result = await pipeline.fit_check(models.RolesResult(roles=[_role("researcher")]))
    assert result == verdict
    args, _ = mock_run.call_args
    assert "researcher" in args[0]
    assert args[1] is models.FitCheckResult


async def test_enrich_roles_enriches_each_role():
    async def enrich(prompt, output_type, **kwargs):
        name = "researcher" if "researcher" in prompt else "writer"
        return _role(name, responsibility="enriched")

    with _patch_run(side_effect=enrich) as mock_run:
        roles = await pipeline.enrich_roles(
            models.RolesResult(roles=[_role("researcher"), _role("writer")])
        )
    assert [r.name for r in roles] == ["researcher", "writer"]
    assert all(r.responsibilities == ["enriched"] for r in roles)
    assert mock_run.call_count == 2
    assert all(c.args[1] is models.RoleSpec for c in mock_run.call_args_list)
