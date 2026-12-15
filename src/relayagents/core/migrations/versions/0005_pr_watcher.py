"""Pull request projections and operational cursor (ADR-0011, ADR-0014)."""

import sqlalchemy as sa
from alembic import op

revision = "0005_pr_watcher"
down_revision = "0004_suggestions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pr_cursors",
        sa.Column("repo", sa.String(160), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fresh_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("baseline", sa.JSON(), nullable=False),
    )
    op.create_table(
        "pull_requests",
        sa.Column("repo", sa.String(160), primary_key=True),
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column("is_open", sa.Boolean(), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("last_event_id", sa.String(40), nullable=False),
    )
    op.create_index("ix_pull_requests_open", "pull_requests", ["repo", "is_open"])
    op.create_table(
        "pending_overlaps",
        sa.Column("repo", sa.String(160), primary_key=True),
        sa.Column("own", sa.Integer(), primary_key=True),
        sa.Column("other", sa.Integer(), primary_key=True),
        sa.Column("recipient", sa.String(64), nullable=False),
    )
    op.create_table(
        "pr_overlaps",
        sa.Column("repo", sa.String(160), primary_key=True),
        sa.Column("first", sa.Integer(), primary_key=True),
        sa.Column("second", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(40), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("pending_overlaps")
    op.drop_table("pr_overlaps")
    op.drop_table("pull_requests")
    op.drop_table("pr_cursors")
