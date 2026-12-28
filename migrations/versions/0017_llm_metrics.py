"""LLM metrics history: daily usage rollup and per-trip outcomes (design §3.4).

Revision ID: 0017
Revises: 0016 (идёт после цепочки main 0014_trip_tags → 0015_trip_history → 0016_email_delivery)
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "llm_usage_daily",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("operation", sa.String(40), nullable=False),
        # '' instead of NULL so the unique key also covers rows without stage/route_source
        sa.Column("stage", sa.String(16), nullable=False, server_default=""),
        sa.Column("route_source", sa.String(20), nullable=False, server_default=""),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False),
        sa.Column("errors", sa.Integer(), nullable=False),
        sa.Column("cancelled", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cached_tokens", sa.BigInteger(), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("web_search_requests", sa.Integer(), nullable=False),
        sa.Column("cost_rub", sa.Numeric(12, 4), nullable=False),
        sa.Column("cost_unknown_calls", sa.Integer(), nullable=False),
        sa.Column("latency_p50_ms", sa.Float()),
        sa.Column("latency_p95_ms", sa.Float()),
        sa.Column("git_shas", JSONB(), nullable=False, server_default="[]"),
        sa.UniqueConstraint("day", "operation", "stage", "route_source", "model", name="uq_llm_usage_daily_key"),
    )
    op.create_index("ix_llm_usage_daily_day", "llm_usage_daily", ["day"])

    op.create_table(
        "trip_outcomes",
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("entry", sa.String(16)),
        sa.Column("created_at", sa.DateTime(timezone=True)),
        sa.Column("first_planned_at", sa.DateTime(timezone=True)),
        sa.Column("route_source", sa.String(20)),
        sa.Column("turns_to_plan", sa.Integer()),
        sa.Column("llm_calls_to_plan", sa.Integer()),
        sa.Column("cost_to_plan_rub", sa.Numeric(12, 4)),
        sa.Column("rebuilds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("checks", JSONB(), nullable=False, server_default="{}"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_trip_outcomes_first_planned_at", "trip_outcomes", ["first_planned_at"])


def downgrade():
    op.drop_table("trip_outcomes")
    op.drop_table("llm_usage_daily")
