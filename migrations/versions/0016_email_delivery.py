"""Separate email submission attempts from usable sign-in codes."""
import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade():
    # Preserve codes issued by the previous API while it is being replaced.
    op.add_column("email_codes", sa.Column("delivery_status", sa.String(16),
                                         nullable=False, server_default="accepted"))


def downgrade():
    op.execute("UPDATE email_codes SET used = true WHERE delivery_status <> 'accepted'")
    op.drop_column("email_codes", "delivery_status")
