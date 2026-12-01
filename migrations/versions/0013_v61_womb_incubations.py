"""V6.1 blank-slate womb incubator tracking table.

Per-schema expand-only migration (safe across PostgreSQL public/womb schemas
and SQLite unit tests). Fully reversible via `downgrade()`.

Revision ID: 0013_v61_womb_incubations
Revises: 0012_v6_strategic_goals_sleep
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013_v61_womb_incubations"
down_revision = "0012_v6_strategic_goals_sleep"
branch_labels = None
depends_on = None


def _json_type():
    return sa.JSON().with_variant(postgresql.JSONB, "postgresql")


def _ts_type():
    return sa.DateTime(timezone=True)


def _current_schema(bind) -> str | None:
    if bind.dialect.name != "postgresql":
        return None
    val = bind.execute(sa.text("SELECT current_schema()")).scalar()
    return str(val) if val else None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cur_schema = _current_schema(bind)

    if not insp.has_table("womb_incubations", schema=cur_schema):
        op.create_table(
            "womb_incubations",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("embryo_key", sa.String(length=64), nullable=False, unique=True),
            sa.Column("proposal_key", sa.String(length=64), nullable=True),
            sa.Column("source_idea_key", sa.String(length=64), nullable=True),
            sa.Column("parent_commit", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("embryo_commit", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("embryo_branch", sa.String(length=96), nullable=False, server_default="evo/auto"),
            sa.Column("generation", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("stage", sa.String(length=24), nullable=False, server_default="FERTILIZED"),
            sa.Column("repair_attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("container_name", sa.String(length=96), nullable=True),
            sa.Column("db_schema", sa.String(length=64), nullable=True),
            sa.Column("api_port", sa.Integer(), nullable=True),
            sa.Column("worktree_path", sa.Text(), nullable=True),
            sa.Column("workspace_path", sa.Text(), nullable=True),
            sa.Column("blank_slate_report", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("parent_baseline_report", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("embryo_trial_report", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("fitness_comparison", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("rollback_tag", sa.String(length=96), nullable=True),
            sa.Column("rollback_image_tag", sa.String(length=96), nullable=True),
            sa.Column("watchdog_report", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("birth_inheritance_report", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.Column("started_at", _ts_type(), nullable=False, server_default=sa.func.now()),
            sa.Column("finished_at", _ts_type(), nullable=True),
            sa.Column("updated_at", _ts_type(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_womb_incubations_stage", "womb_incubations", ["stage"])
        op.create_index("ix_womb_incubations_started", "womb_incubations", ["started_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cur_schema = _current_schema(bind)

    if insp.has_table("womb_incubations", schema=cur_schema):
        op.drop_index("ix_womb_incubations_started", table_name="womb_incubations")
        op.drop_index("ix_womb_incubations_stage", table_name="womb_incubations")
        op.drop_table("womb_incubations")
