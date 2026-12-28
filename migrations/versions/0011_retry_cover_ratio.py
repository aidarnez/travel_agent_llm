"""Retry failed GPT Image city covers after correcting the aspect ratio.

Revision ID: 0011
Revises: 0010
"""
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    # Prior requests for this model could be rejected on 21:9 before generation.
    # Release their cooldown once without modifying ready assets or active jobs.
    op.execute("""
        UPDATE illustrations
        SET started_at = NULL, retry_after = NULL, lease_until = NULL, token = NULL
        WHERE kind = 'city' AND style_version = 'remanso-gpt-cover-v2'
          AND status = 'failed' AND image_data IS NULL
          AND (image_model IS NULL OR image_model = 'openai/gpt-5.4-image-2')
    """)


def downgrade():
    pass
