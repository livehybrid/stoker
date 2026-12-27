"""add triggers and trigger_fires (on-demand detection triggers)

Revision ID: 0009_triggers
Revises: 0008_run_pause
Create Date: 2026-12-27

A trigger is a saved one-shot: a small, known set of events fired at a target
on demand, sent by the control plane itself. trigger_fires is its history, one
row per firing.

Defensive like 0003 to 0008: a table that already exists (a database adopted
by create_all) is skipped.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0009_triggers"
down_revision = "0008_run_pause"
branch_labels = None
depends_on = None

JSON_VARIANT = JSONB().with_variant(sa.JSON(), "sqlite")


def _tables(insp):
    # type: (object) -> set
    try:
        return set(insp.get_table_names())
    except Exception:  # pragma: no cover - defensive
        return set()


def upgrade():
    have = _tables(sa.inspect(op.get_bind()))
    if "triggers" not in have:
        op.create_table(
            "triggers",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("pack_id", sa.Integer(), sa.ForeignKey("packs.id"), nullable=True),
            sa.Column("events_text", sa.Text(), nullable=True),
            sa.Column("target_id", sa.Integer(), sa.ForeignKey("targets.id"),
                      nullable=False),
            sa.Column("overrides_json", JSON_VARIANT, nullable=True),
            sa.Column("options_json", JSON_VARIANT, nullable=True),
            sa.Column("created_by", sa.String(255), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("name"),
        )
    if "trigger_fires" not in have:
        op.create_table(
            "trigger_fires",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("trigger_id", sa.Integer(), sa.ForeignKey("triggers.id"),
                      nullable=False),
            sa.Column("fire_id", sa.String(32), nullable=False),
            sa.Column("fired_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("fired_by", sa.String(255), nullable=True),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("events_total", sa.Integer(), nullable=False),
            sa.Column("events_sent", sa.Integer(), nullable=False),
            sa.Column("bytes_sent", sa.BigInteger(), nullable=False),
            sa.Column("earliest_s", sa.Float(), nullable=True),
            sa.Column("latest_s", sa.Float(), nullable=True),
            sa.Column("duration_ms", sa.Float(), nullable=True),
            sa.Column("http_status", sa.Integer(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("detail_json", JSON_VARIANT, nullable=True),
            sa.UniqueConstraint("fire_id"),
        )
        op.create_index("ix_trigger_fires_trigger_fired", "trigger_fires",
                        ["trigger_id", "fired_at"])


def downgrade():
    have = _tables(sa.inspect(op.get_bind()))
    if "trigger_fires" in have:
        op.drop_index("ix_trigger_fires_trigger_fired", table_name="trigger_fires")
        op.drop_table("trigger_fires")
    if "triggers" in have:
        op.drop_table("triggers")
