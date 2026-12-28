"""Store trip list customizations and retain soft-deleted trips."""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("trips", sa.Column("display_title", sa.String(255), nullable=True))
    op.add_column("trips", sa.Column("icon", sa.String(32), nullable=True))
    op.add_column("trips", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("trips", "deleted_at")
    op.drop_column("trips", "icon")
    op.drop_column("trips", "display_title")
