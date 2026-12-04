"""Integration tests for Alembic async migration helpers and env.py template."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from sqlalchemy import text

from shetabpy.database import (
    DatabaseConfig,
    SQLAlchemyDatabase,
    build_alembic_config,
    downgrade,
    render_alembic_env_template,
    upgrade_head,
)


def test_alembic_template_and_upgrade_downgrade_cycle(tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    versions_dir = migrations_dir / "versions"
    versions_dir.mkdir(parents=True)

    env_source = render_alembic_env_template()
    assert not re.search(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)", env_source)
    (migrations_dir / "env.py").write_text(env_source, encoding="utf-8")

    (versions_dir / "0001_create_accounts.py").write_text(
        '''"""create accounts table"""

from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email", sa.String(255), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("accounts")
''',
        encoding="utf-8",
    )

    db_file = tmp_path / "migrations_test.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    cfg = build_alembic_config(str(migrations_dir), db_url)

    upgrade_head(cfg)

    async def _table_exists() -> bool:
        db = SQLAlchemyDatabase(DatabaseConfig(url=db_url, use_null_pool=True))
        try:
            async with db.engine.connect() as conn:
                res = await conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table' AND name='accounts'")
                )
                return res.scalar_one_or_none() == "accounts"
        finally:
            await db.shutdown()

    assert asyncio.run(_table_exists()) is True

    downgrade(cfg, "base")
    assert asyncio.run(_table_exists()) is False
