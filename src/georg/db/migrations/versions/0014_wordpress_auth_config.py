# SPDX-License-Identifier: AGPL-3.0-only
"""Versioned WordPress single sign-on configuration (ADR 0005).

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TRIGGERS = {
    "trg_wordpress_auth_versions_no_delete": """
        CREATE TRIGGER trg_wordpress_auth_versions_no_delete
        BEFORE DELETE ON wordpress_auth_versions
        BEGIN
            SELECT RAISE(ABORT, 'wordpress auth versions cannot be deleted');
        END
    """,
    "trg_wordpress_auth_versions_immutable": """
        CREATE TRIGGER trg_wordpress_auth_versions_immutable
        BEFORE UPDATE ON wordpress_auth_versions
        WHEN NEW.id IS NOT OLD.id
            OR NEW.number IS NOT OLD.number
            OR NEW.enabled IS NOT OLD.enabled
            OR NEW.site_url IS NOT OLD.site_url
            OR NEW.key_id IS NOT OLD.key_id
            OR NEW.key_ref IS NOT OLD.key_ref
            OR NEW.allow_insecure_http IS NOT OLD.allow_insecure_http
            OR NEW.source IS NOT OLD.source
            OR NEW.restored_from_version_id IS NOT OLD.restored_from_version_id
            OR NEW.created_at IS NOT OLD.created_at
            OR NEW.created_by IS NOT OLD.created_by
            OR (NEW.secrets_ciphertext IS NOT OLD.secrets_ciphertext
                AND NEW.secrets_ciphertext IS NOT NULL)
            OR (OLD.last_worked_at IS NOT NULL
                AND (NEW.last_worked_at IS NULL OR NEW.last_worked_at < OLD.last_worked_at))
        BEGIN
            SELECT RAISE(ABORT, 'wordpress auth versions are immutable');
        END
    """,
}


def upgrade() -> None:
    op.create_table(
        "wordpress_auth_config",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("current_version_id", sa.Integer(), nullable=True),
        sa.Column("seeded_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_wordpress_auth_config_single_row")),
        sa.ForeignKeyConstraint(
            ["current_version_id"],
            ["wordpress_auth_versions.id"],
            name=op.f("fk_wordpress_auth_config_current_version_id_wordpress_auth_versions"),
            use_alter=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wordpress_auth_config")),
    )

    op.create_table(
        "wordpress_auth_versions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("site_url", sa.String(), nullable=True),
        sa.Column("key_id", sa.String(), nullable=True),
        sa.Column("key_ref", sa.String(), nullable=True),
        sa.Column("allow_insecure_http", sa.Boolean(), nullable=False),
        sa.Column("secrets_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("restored_from_version_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("last_worked_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("number >= 1", name=op.f("ck_wordpress_auth_versions_number")),
        sa.CheckConstraint(
            "source IN ('toml_import', 'ui', 'restore', 'cli')",
            name=op.f("ck_wordpress_auth_versions_source"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_wordpress_auth_versions_created_by_users"),
        ),
        sa.ForeignKeyConstraint(
            ["restored_from_version_id"],
            ["wordpress_auth_versions.id"],
            name=op.f(
                "fk_wordpress_auth_versions_restored_from_version_id_wordpress_auth_versions"
            ),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wordpress_auth_versions")),
        sa.UniqueConstraint("number", name=op.f("uq_wordpress_auth_versions_number")),
    )

    for sql in TRIGGERS.values():
        op.execute(sql)


def downgrade() -> None:
    for name in reversed(list(TRIGGERS)):
        op.execute(f"DROP TRIGGER IF EXISTS {name}")
    op.drop_table("wordpress_auth_config")
    op.drop_table("wordpress_auth_versions")
