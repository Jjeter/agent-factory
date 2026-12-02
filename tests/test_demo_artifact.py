"""Structural tests for the committed demo cluster artifact."""

from tests.conftest import REPO_ROOT

DEMO = REPO_ROOT / "clusters" / "demo-date-arithmetic"


def test_demo_artifact_docker_compose_exists():
    """clusters/demo-date-arithmetic/docker-compose.yml exists."""
    assert (DEMO / "docker-compose.yml").exists()


def test_demo_artifact_launch_sh_exists():
    """clusters/demo-date-arithmetic/launch.sh exists."""
    assert (DEMO / "launch.sh").exists()


def test_demo_artifact_env_example_exists():
    """clusters/demo-date-arithmetic/.env.example exists."""
    assert (DEMO / ".env.example").exists()


def test_cluster_db_seeded():
    """clusters/demo-date-arithmetic/db/cluster.db has >= 2 rows in agent_status."""
    import sqlite3

    conn = sqlite3.connect(f"file:{DEMO / 'db' / 'cluster.db'}?mode=ro", uri=True)
    count = conn.execute("SELECT count(*) FROM agent_status").fetchone()[0]
    conn.close()
    assert count >= 2


def test_readme_exists():
    """README.md exists at the project root."""
    assert (REPO_ROOT / "README.md").exists()
