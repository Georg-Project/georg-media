# SPDX-License-Identifier: AGPL-3.0-only
"""Versioned input and output module configurations (ADR 0004).

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TRIGGERS = {
    "trg_module_config_versions_no_delete": """
        CREATE TRIGGER trg_module_config_versions_no_delete
        BEFORE DELETE ON module_config_versions
        BEGIN
            SELECT RAISE(ABORT, 'module config versions cannot be deleted');
        END
    """,
    "trg_module_config_versions_immutable": """
        CREATE TRIGGER trg_module_config_versions_immutable
        BEFORE UPDATE ON module_config_versions
        WHEN NEW.id IS NOT OLD.id
            OR NEW.module_config_id IS NOT OLD.module_config_id
            OR NEW.number IS NOT OLD.number
            OR NEW.renditions IS NOT OLD.renditions
            OR NEW.transcript IS NOT OLD.transcript
            OR NEW.options_json IS NOT OLD.options_json
            OR NEW.source IS NOT OLD.source
            OR NEW.restored_from_version_id IS NOT OLD.restored_from_version_id
            OR NEW.created_at IS NOT OLD.created_at
            OR NEW.created_by IS NOT OLD.created_by
            OR (NEW.secrets_ciphertext IS NOT OLD.secrets_ciphertext
                AND NEW.secrets_ciphertext IS NOT NULL)
            OR (OLD.last_worked_at IS NOT NULL
                AND (NEW.last_worked_at IS NULL OR NEW.last_worked_at < OLD.last_worked_at))
        BEGIN
            SELECT RAISE(ABORT, 'module config versions are immutable');
        END
    """,
    "trg_module_configs_current_version_owner": """
        CREATE TRIGGER trg_module_configs_current_version_owner
        BEFORE UPDATE OF current_version_id ON module_configs
        WHEN NEW.current_version_id IS NOT NULL
            AND (SELECT module_config_id FROM module_config_versions
                 WHERE id = NEW.current_version_id) IS NOT NEW.id
        BEGIN
            SELECT RAISE(ABORT, 'current version belongs to another module');
        END
    """,
    "trg_module_configs_identity_immutable": """
        CREATE TRIGGER trg_module_configs_identity_immutable
        BEFORE UPDATE ON module_configs
        WHEN NEW.kind IS NOT OLD.kind
            OR NEW.name IS NOT OLD.name
            OR NEW.module_type IS NOT OLD.module_type
        BEGIN
            SELECT RAISE(ABORT, 'module kind, name, and type cannot be changed');
        END
    """,
}


def upgrade() -> None:
    with op.batch_alter_table("instance_identity", schema=None) as batch_op:
        batch_op.add_column(sa.Column("modules_seeded_at", sa.DateTime(), nullable=True))

    op.create_table(
        "module_configs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("module_type", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("current_version_id", sa.Integer(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("kind IN ('input', 'output')", name=op.f("ck_module_configs_kind")),
        sa.ForeignKeyConstraint(
            ["current_version_id"],
            ["module_config_versions.id"],
            name=op.f("fk_module_configs_current_version_id_module_config_versions"),
            use_alter=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_module_configs")),
        sa.UniqueConstraint("kind", "name", name=op.f("uq_module_configs_kind_name")),
    )

    op.create_table(
        "module_config_versions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("module_config_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("renditions", sa.JSON(), nullable=False),
        sa.Column("transcript", sa.Boolean(), nullable=False),
        sa.Column("options_json", sa.JSON(), nullable=False),
        sa.Column("secrets_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("restored_from_version_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("last_worked_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("number >= 1", name=op.f("ck_module_config_versions_number")),
        sa.CheckConstraint(
            "source IN ('toml_import', 'ui', 'restore')",
            name=op.f("ck_module_config_versions_source"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_module_config_versions_created_by_users"),
        ),
        sa.ForeignKeyConstraint(
            ["module_config_id"],
            ["module_configs.id"],
            name=op.f("fk_module_config_versions_module_config_id_module_configs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["restored_from_version_id"],
            ["module_config_versions.id"],
            name=op.f("fk_module_config_versions_restored_from_version_id_module_config_versions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_module_config_versions")),
        sa.UniqueConstraint(
            "module_config_id",
            "number",
            name=op.f("uq_module_config_versions_module_config_id_number"),
        ),
    )
    with op.batch_alter_table("module_config_versions", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_module_config_versions_module_config_id"),
            ["module_config_id"],
            unique=False,
        )

    for sql in TRIGGERS.values():
        op.execute(sql)


def downgrade() -> None:
    for name in reversed(list(TRIGGERS)):
        op.execute(f"DROP TRIGGER IF EXISTS {name}")

    with op.batch_alter_table("module_config_versions", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_module_config_versions_module_config_id"))
    op.drop_table("module_config_versions")
    op.drop_table("module_configs")

    with op.batch_alter_table("instance_identity", schema=None) as batch_op:
        batch_op.drop_column("modules_seeded_at")
