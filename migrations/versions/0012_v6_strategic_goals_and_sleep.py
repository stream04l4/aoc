"""V6.0 derived strategic goals, priority tiers, and sleep consolidation tables.

Per-schema expand-only migration (safe across both PostgreSQL public / candidate
schemas and SQLite unit tests). Fully reversible via `downgrade()`.

Revision ID: 0012_v6_strategic_goals_sleep
Revises: 0011_v5_evolution_control_plane
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_v6_strategic_goals_sleep"
down_revision = "0011_v5_evolution_control_plane"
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

    if insp.has_table("active_goals", schema=cur_schema):
        ag_cols = {c["name"] for c in insp.get_columns("active_goals", schema=cur_schema)}
        if "strategic_goal_key" not in ag_cols:
            op.add_column("active_goals", sa.Column("strategic_goal_key", sa.String(length=96), nullable=True))
            op.create_index("ix_active_goals_strategic_goal_key", "active_goals", ["strategic_goal_key"])
        if "priority_tier" not in ag_cols:
            op.add_column("active_goals", sa.Column("priority_tier", sa.String(length=16), nullable=True))

    if not insp.has_table("strategic_goals", schema=cur_schema):
        op.create_table(
            "strategic_goals",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("goal_key", sa.String(length=96), nullable=False, unique=True),
            sa.Column("parent_drive", sa.String(length=32), nullable=False),
            sa.Column("secondary_drive", sa.String(length=32), nullable=True),
            sa.Column("category", sa.String(length=48), nullable=False),
            sa.Column("title", sa.String(length=200), nullable=False),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="ACTIVE"),
            sa.Column("milestones", _json_type(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("success_metrics", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("baseline_metrics", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("latest_metrics", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("value_score", sa.Float(), nullable=False, server_default="0.5"),
            sa.Column("value_tier", sa.String(length=24), nullable=False, server_default="NEUTRAL"),
            sa.Column("priority_weight", sa.Float(), nullable=False, server_default="1.0"),
            sa.Column("cycles_invested", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tasks_succeeded", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tasks_failed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("evaluation_history", _json_type(), nullable=False, server_default=sa.text("'[]'")),
            sa.Column("origin", sa.String(length=48), nullable=False, server_default="meta_reflection"),
            sa.Column("prune_reason", sa.Text(), nullable=True),
            sa.Column("last_evaluated_at", _ts_type(), nullable=True),
            sa.Column("last_progressed_at", _ts_type(), nullable=True),
            sa.Column("created_at", _ts_type(), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", _ts_type(), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_strategic_goals_status_drive", "strategic_goals", ["status", "parent_drive"])
        op.create_index("ix_strategic_goals_value", "strategic_goals", ["status", "value_score"])

    if not insp.has_table("sleep_consolidation_runs", schema=cur_schema):
        op.create_table(
            "sleep_consolidation_runs",
            sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
            sa.Column("run_key", sa.String(length=64), nullable=False, unique=True),
            sa.Column("trigger_reason", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=24), nullable=False, server_default="RUNNING"),
            sa.Column("preempted_by_tier", sa.String(length=16), nullable=True),
            sa.Column("memories_compacted", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("skills_tidied", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("goals_evaluated", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("goals_pruned", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("bytes_reclaimed", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("duration_seconds", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column("summary", _json_type(), nullable=False, server_default=sa.text("'{}'")),
            sa.Column("started_at", _ts_type(), nullable=False, server_default=sa.func.now()),
            sa.Column("ended_at", _ts_type(), nullable=True),
        )
        op.create_index("ix_sleep_runs_started", "sleep_consolidation_runs", ["started_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cur_schema = _current_schema(bind)

    if insp.has_table("sleep_consolidation_runs", schema=cur_schema):
        op.drop_index("ix_sleep_runs_started", table_name="sleep_consolidation_runs")
        op.drop_table("sleep_consolidation_runs")

    if insp.has_table("strategic_goals", schema=cur_schema):
        op.drop_index("ix_strategic_goals_value", table_name="strategic_goals")
        op.drop_index("ix_strategic_goals_status_drive", table_name="strategic_goals")
        op.drop_table("strategic_goals")

    if insp.has_table("active_goals", schema=cur_schema):
        ag_cols = {c["name"] for c in insp.get_columns("active_goals", schema=cur_schema)}
        if "priority_tier" in ag_cols:
            op.drop_column("active_goals", "priority_tier")
        if "strategic_goal_key" in ag_cols:
            ixs = {ix["name"] for ix in insp.get_indexes("active_goals", schema=cur_schema)}
            if "ix_active_goals_strategic_goal_key" in ixs:
                op.drop_index("ix_active_goals_strategic_goal_key", table_name="active_goals")
            op.drop_column("active_goals", "strategic_goal_key")
