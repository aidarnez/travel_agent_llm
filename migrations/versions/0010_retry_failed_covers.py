"""Allow failed v2 city covers to retry after the image API recovery.

Revision ID: 0010
Revises: 0009
"""
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    # Keep completed bytes and all legacy SVGs untouched. Failed rows can
    # be claimed again under the same cache key, after this one-time fix.
    op.execute("""
        UPDATE illustrations
        SET started_at = NULL, retry_after = NULL, lease_until = NULL,
            token = NULL, status = 'failed'
        WHERE style_version = 'remanso-gpt-cover-v2' AND kind = 'city'
          AND image_data IS NULL
          AND (status = 'failed' OR
               (status = 'generating' AND lease_until < now()))
    """)


def downgrade():
    # No schema change: a reset retry lease does not need restoration.
    pass
