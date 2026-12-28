"""Store tags on saved trips."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("trips", sa.Column("tags", JSONB, server_default="[]", nullable=False))


def downgrade():
    op.drop_column("trips", "tags")
