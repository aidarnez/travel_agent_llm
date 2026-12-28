"""Shared, reusable city and place SVG illustrations.

Revision ID: 0008
Revises: 0007
"""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    table = op.create_table(
        "illustrations",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("city", sa.String(255), nullable=False),
        sa.Column("style_version", sa.String(64), nullable=False),
        sa.Column("svg", sa.Text()),
        sa.Column("source", sa.String(20)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("token", sa.String(32)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("retry_after", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_illustrations_city", "illustrations", ["city"])
    op.create_index("ix_illustrations_started_at", "illustrations", ["started_at"])
    op.create_index("ix_illustrations_status", "illustrations", ["status"])

    # Initial editorial collection, written once to the shared database.
    directory = Path(__file__).resolve().parents[2] / "web" / "illustrations"
    seeds = [
        ('Москва', '1c04fb60340d05a82cc3ab7f0849813b60c81a7536293f092083efd5f835e6f1', 'moscow'),
        ('Санкт-Петербург', '98fe1c558c28aa3135d81eb040eb28f8359af4d0cd005bc56eabd15660c1e134', 'petersburg'),
        ('Казань', 'd35bb1388073388bbbdbacd1518ac73917f0ade6655eba759faf951c1d8293d6', 'kazan'),
        ('Сочи', 'cb1f92158744fef5481f676e023d66fc37bb1d0af01b982592338906707f1d81', 'sochi'),
        ('Калининград', 'a2437bc5ec7185dcd686886152f566cb94eb3502dedb6cb7be33deffdb5d138c', 'kaliningrad'),
        ('Нижний Новгород', '8653945f17189a385e81105bb7bdd204e630b31cfe2752797930b197ce59e664', 'nizhny'),
    ]
    op.bulk_insert(table, [
        dict(key=key, kind="city", title=title, city=title, style_version="remanso-postcard-v1",
             svg=(directory / (filename + ".svg")).read_text(encoding="utf-8"),
             source="editorial", status="ready")
        for title, key, filename in seeds
    ])


def downgrade():
    op.drop_table("illustrations")
