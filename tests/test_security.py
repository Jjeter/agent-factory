"""Security tests: cross-cluster DB isolation.

Worker tool and MCP containment is tested in test_claude_cli.py (the flags every
`claude -p` run gets) and test_worker.py (the role's claude_tools reach the run).
"""
import pytest
from pathlib import Path


# ── Cross-cluster DB isolation ───────────────────────────────────────


@pytest.mark.asyncio
async def test_cross_cluster_db_isolation(tmp_path):
    """Two DatabaseManager instances pointing to different paths are fully isolated."""
    from runtime.database import DatabaseManager

    db_a_path = tmp_path / "cluster_a" / "cluster.db"
    db_b_path = tmp_path / "cluster_b" / "cluster.db"
    db_a_path.parent.mkdir()
    db_b_path.parent.mkdir()

    manager_a = DatabaseManager(db_a_path)
    manager_b = DatabaseManager(db_b_path)

    # Seed cluster A
    conn_a = await manager_a.open_write()
    await manager_a.init_schema(conn_a)
    await conn_a.execute(
        "INSERT INTO goals (id, title, description) VALUES ('g1', 'Cluster A Goal', 'Description')"
    )
    await conn_a.commit()
    await conn_a.close()

    # Initialize cluster B (empty)
    conn_b = await manager_b.open_write()
    await manager_b.init_schema(conn_b)
    async with conn_b.execute("SELECT COUNT(*) FROM goals") as cur:
        row = await cur.fetchone()
    count = row[0]
    await conn_b.close()

    assert count == 0, f"Cluster B must not see Cluster A's data, got {count} goals"
