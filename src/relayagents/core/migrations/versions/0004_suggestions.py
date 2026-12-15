"""suggestions and suggestion_stats: projections behind reviewer suggestions (ADR-0014)

Revision ID: 0004_suggestions
Revises: 0003
Create Date: 2026-12-06

Both tables are derived from ``suggestion.made`` and ``suggestion.resolved`` events, so they start
empty and ``relay replay --rebuild-projections`` can refill them at any time.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_suggestions"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "suggestions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("requester", sa.String(64), nullable=False),
        sa.Column("top_candidate", sa.String(64), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("chosen", sa.String(64), nullable=True),
        sa.Column("source_event_id", sa.String(40), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_suggestions_requester", "suggestions", ["requester"])

    op.create_table(
        "suggestion_stats",
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("requester", sa.String(64), primary_key=True),
        sa.Column("accepted", sa.Integer(), nullable=False),
        sa.Column("rejected", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("suggestion_stats")
    op.drop_index("ix_suggestions_requester", table_name="suggestions")
    op.drop_table("suggestions")
