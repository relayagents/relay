"""The deployment command upgrades to a single Alembic head."""

from pathlib import Path

from alembic.script import ScriptDirectory


def test_migrations_have_one_head() -> None:
    root = Path(__file__).resolve().parents[1]
    scripts = ScriptDirectory(str(root / "src/relayagents/core/migrations"))
    assert len(scripts.get_heads()) == 1, "Chain concurrent migrations before merging"
