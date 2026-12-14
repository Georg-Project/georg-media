# SPDX-License-Identifier: AGPL-3.0-only
"""Link users to WordPress identities.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("external_id", sa.String(), nullable=True))
        batch.create_unique_constraint(op.f("uq_users_external_id"), ["external_id"])
    op.create_table(
        "login_tokens",
        sa.Column("token_hash", sa.String(length=64), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "consumed_assertions",
        sa.Column("jti", sa.String(length=64), primary_key=True),
        sa.Column("consumed_at", sa.DateTime(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("consumed_assertions")
    op.drop_table("login_tokens")
    with op.batch_alter_table("users") as batch:
        batch.drop_constraint(op.f("uq_users_external_id"), type_="unique")
        batch.drop_column("external_id")
