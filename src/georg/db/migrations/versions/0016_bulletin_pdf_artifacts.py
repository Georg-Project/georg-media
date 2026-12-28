# SPDX-License-Identifier: AGPL-3.0-only
"""Allow cataloguing service bulletin PDFs as artifacts.

Revision ID: 0016
Revises: 0015
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = (
    "kind IN ('source_media', 'service_audio', 'analysis_audio', 'segments',"
    " 'boundary_proposal', 'sermon_audio', 'transcript_raw', 'transcript_formatted',"
    " 'metadata_proposal', 'rendition')"
)
NEW = (
    "kind IN ('source_media', 'service_audio', 'analysis_audio', 'segments',"
    " 'boundary_proposal', 'sermon_audio', 'transcript_raw', 'transcript_formatted',"
    " 'metadata_proposal', 'rendition', 'bulletin_pdf')"
)


def upgrade() -> None:
    with op.batch_alter_table("artifacts", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_artifacts_kind"), type_="check")
        batch_op.create_check_constraint("kind", NEW)


def downgrade() -> None:
    # The old schema cannot represent bulletin rows; removing their catalog entries is
    # the schema rollback. Content-addressed bytes in the artifact store are left alone.
    op.execute("DELETE FROM artifacts WHERE kind = 'bulletin_pdf'")
    with op.batch_alter_table("artifacts", schema=None) as batch_op:
        batch_op.drop_constraint(op.f("ck_artifacts_kind"), type_="check")
        batch_op.create_check_constraint("kind", OLD)
