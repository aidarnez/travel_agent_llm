"""Persist multi-city stop occurrences, transport legs and route revisions."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("trips", sa.Column("route_revision", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "trip_stops",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("trips.id", ondelete="CASCADE"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("days", sa.Integer(), nullable=False),
        sa.Column("city", postgresql.JSONB(), nullable=False),
        sa.Column("stay", postgresql.JSONB(), nullable=True),
        sa.CheckConstraint("position >= 0 AND days BETWEEN 1 AND 60", name="ck_trip_stops_range"),
    )
    op.create_index("ix_trip_stops_trip_id", "trip_stops", ["trip_id"])
    op.create_table(
        "trip_legs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("trips.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_stop_id", sa.String(32), sa.ForeignKey("trip_stops.id", ondelete="CASCADE")),
        sa.Column("to_stop_id", sa.String(32), sa.ForeignKey("trip_stops.id", ondelete="CASCADE")),
        sa.Column("origin", postgresql.JSONB(), nullable=False),
        sa.Column("destination", postgresql.JSONB(), nullable=False),
        sa.Column("travel", postgresql.JSONB()),
        sa.CheckConstraint("from_stop_id IS NOT NULL OR to_stop_id IS NOT NULL", name="ck_trip_legs_endpoint"),
    )
    op.create_index("ix_trip_legs_trip_id", "trip_legs", ["trip_id"])
    op.add_column("trip_items", sa.Column(
        "stop_id", sa.String(32), sa.ForeignKey("trip_stops.id", ondelete="SET NULL", name="fk_trip_items_stop_id")))
    op.add_column("trip_items", sa.Column(
        "leg_id", sa.String(32), sa.ForeignKey("trip_legs.id", ondelete="SET NULL", name="fk_trip_items_leg_id")))


def downgrade():
    op.drop_column("trip_items", "leg_id")
    op.drop_column("trip_items", "stop_id")
    op.drop_table("trip_legs")
    op.drop_table("trip_stops")
    op.drop_column("trips", "route_revision")
