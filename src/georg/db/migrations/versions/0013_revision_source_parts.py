# SPDX-License-Identifier: AGPL-3.0-only
"""Sermon revisions record the ordered recording parts their timelines use.

Revision ID: 0013
Revises: 0012
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORIGINAL_TRIGGER = """
    CREATE TRIGGER trg_sermon_revisions_immutable
    BEFORE UPDATE ON sermon_revisions
    WHEN OLD.sermon_audio_artifact_id IS NOT NULL
        OR NEW.id IS NOT OLD.id
        OR NEW.sermon_id IS NOT OLD.sermon_id
        OR NEW.parent_revision_id IS NOT OLD.parent_revision_id
        OR NEW.number IS NOT OLD.number
        OR NEW.author IS NOT OLD.author
        OR NEW.service_start_ms IS NOT OLD.service_start_ms
        OR NEW.sermon_start_ms IS NOT OLD.sermon_start_ms
        OR NEW.sermon_end_ms IS NOT OLD.sermon_end_ms
        OR NEW.service_end_ms IS NOT OLD.service_end_ms
        OR NEW.metadata_json IS NOT OLD.metadata_json
        OR NEW.transcript_markdown IS NOT OLD.transcript_markdown
        OR NEW.field_origins_json IS NOT OLD.field_origins_json
        OR NEW.content_hash IS NOT OLD.content_hash
        OR NEW.created_at IS NOT OLD.created_at
    BEGIN
        SELECT RAISE(ABORT, 'sermon revisions are immutable');
    END
"""

TRIGGER = """
    CREATE TRIGGER trg_sermon_revisions_immutable
    BEFORE UPDATE ON sermon_revisions
    WHEN OLD.sermon_audio_artifact_id IS NOT NULL
        OR NEW.id IS NOT OLD.id
        OR NEW.sermon_id IS NOT OLD.sermon_id
        OR NEW.parent_revision_id IS NOT OLD.parent_revision_id
        OR NEW.number IS NOT OLD.number
        OR NEW.author IS NOT OLD.author
        OR NEW.service_start_ms IS NOT OLD.service_start_ms
        OR NEW.sermon_start_ms IS NOT OLD.sermon_start_ms
        OR NEW.sermon_end_ms IS NOT OLD.sermon_end_ms
        OR NEW.service_end_ms IS NOT OLD.service_end_ms
        OR NEW.metadata_json IS NOT OLD.metadata_json
        OR NEW.transcript_markdown IS NOT OLD.transcript_markdown
        OR NEW.field_origins_json IS NOT OLD.field_origins_json
        OR NEW.source_parts_json IS NOT OLD.source_parts_json
        OR NEW.content_hash IS NOT OLD.content_hash
        OR NEW.created_at IS NOT OLD.created_at
    BEGIN
        SELECT RAISE(ABORT, 'sermon revisions are immutable');
    END
"""

SERMONS_CURRENT_REVISION_TRIGGER = """
    CREATE TRIGGER trg_sermons_current_revision_owner
    BEFORE UPDATE OF current_revision_id ON sermons
    WHEN NEW.current_revision_id IS NOT NULL
        AND (SELECT sermon_id FROM sermon_revisions WHERE id = NEW.current_revision_id)
            IS NOT NEW.id
    BEGIN
        SELECT RAISE(ABORT, 'current revision belongs to another sermon');
    END
"""

APPROVALS_CURRENT_REVISION_TRIGGER = """
    CREATE TRIGGER trg_approvals_current_revision_only
    BEFORE INSERT ON approvals
    WHEN NEW.revision_id IS NOT (
        SELECT s.current_revision_id
        FROM sermon_revisions r JOIN sermons s ON s.id = r.sermon_id
        WHERE r.id = NEW.revision_id
    )
    BEGIN
        SELECT RAISE(ABORT, 'only the current revision can be approved');
    END
"""


def _drop_triggers() -> None:
    for name in (
        "trg_sermon_revisions_immutable",
        "trg_sermons_current_revision_owner",
        "trg_approvals_current_revision_only",
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {name}")


def _create_triggers(revision_trigger: str) -> None:
    op.execute(revision_trigger)
    op.execute(SERMONS_CURRENT_REVISION_TRIGGER)
    op.execute(APPROVALS_CURRENT_REVISION_TRIGGER)


def upgrade() -> None:
    _drop_triggers()
    with op.batch_alter_table("sermon_revisions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("source_parts_json", sa.JSON(), nullable=False, server_default="[]")
        )

    connection = op.get_bind()
    revisions = connection.execute(
        sa.text(
            "SELECT r.id, s.service_id FROM sermon_revisions r JOIN sermons s ON s.id = r.sermon_id"
        )
    ).all()
    for revision_id, service_id in revisions:
        refs = (
            connection.execute(
                sa.text(
                    "SELECT ref FROM source_parts"
                    " WHERE service_id = :service_id AND included ORDER BY position"
                ),
                {"service_id": service_id},
            )
            .scalars()
            .all()
        )
        connection.execute(
            sa.text("UPDATE sermon_revisions SET source_parts_json = :refs WHERE id = :id"),
            {"refs": json.dumps(refs), "id": revision_id},
        )

    with op.batch_alter_table("sermon_revisions", schema=None) as batch_op:
        batch_op.alter_column("source_parts_json", server_default=None)
    _create_triggers(TRIGGER)


def downgrade() -> None:
    _drop_triggers()
    with op.batch_alter_table("sermon_revisions", schema=None) as batch_op:
        batch_op.drop_column("source_parts_json")
    _create_triggers(ORIGINAL_TRIGGER)
