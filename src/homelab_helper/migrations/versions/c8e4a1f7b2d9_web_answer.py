"""web_answer table

An Approve or Deny given on a web page (Phase 16.2): written by the web
process, acted on by the approval listener. One row per proposal.

Revision ID: c8e4a1f7b2d9
Revises: b6d2e8f1a3c7
Create Date: 2026-12-19 18:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8e4a1f7b2d9"
down_revision: str | Sequence[str] | None = "b6d2e8f1a3c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "web_answer",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("proposal_id", sa.Uuid(), sa.ForeignKey("proposal_log.id"), nullable=False),
        sa.Column("approved", sa.Boolean(), nullable=False),
        sa.Column("responder", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("answered_at", sa.DateTime(), nullable=False),
        sa.Column("settled_at", sa.DateTime(), nullable=True),
        sa.Column("outcome", sa.String(length=255), nullable=True),
        sa.UniqueConstraint("proposal_id", name="uq_web_answer_proposal"),
    )


def downgrade() -> None:
    op.drop_table("web_answer")
