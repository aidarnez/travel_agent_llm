"""Persist generated raster city covers without modifying historical SVGs.

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("illustrations", sa.Column("image_data", sa.LargeBinary(), nullable=True))
    op.add_column("illustrations", sa.Column("image_model", sa.String(100), nullable=True))


def downgrade():
    op.drop_column("illustrations", "image_model")
    op.drop_column("illustrations", "image_data")
