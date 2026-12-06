"""Job queue and stored over-time paths.

  jobs         queued work run by workers (backend/jobs.py, backend/worker.py): recalculations
               after a weights Save, batch estimates and over-time paths. Partial unique indexes
               keep one queued or running job per dedupe key, and at most one recalculation
               queued and one running.
  claim_paths  each claim's over-time cost and complexity paths (backend/paths.py), keyed by
               claim, kind, model and model version, so the API never runs a model for them.

The app role (the API and the workers) may read, add and update both; it may not delete or
truncate them. Estimates stay append-only (migration 0001).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _app_role() -> str:
    """The app role's name, quoted for SQL (set by backend/migrations/env.py)."""
    return op.get_context().dialect.identifier_preparer.quote(context.config.attributes["app_role"])


def upgrade() -> None:
    op.create_table(
        "jobs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),  # SERIAL
        sa.Column("job_type", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("error_summary", sa.String(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.Column("dedupe_key", sa.String(), nullable=True),
        sa.Column("replaced_by", sa.Integer(), nullable=True),
        sa.Column("weights_version", sa.Integer(), nullable=True),
        sa.Column("cost_model", sa.String(), nullable=True),
        sa.Column("cost_model_version", sa.String(), nullable=True),
        sa.Column("complexity_model", sa.String(), nullable=True),
        sa.Column("complexity_model_version", sa.String(), nullable=True),
        sa.Column("worker_id", sa.String(), nullable=True),
        sa.Column("lease_token", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("run_after", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="jobs_pkey"),
        sa.ForeignKeyConstraint(["replaced_by"], ["jobs.id"], name="jobs_replaced_by_fkey"),
        sa.CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')",
                           name="ck_jobs_status"),
        sa.CheckConstraint("attempts >= 0 AND max_attempts >= 1", name="ck_jobs_attempts"),
    )
    op.create_index("ix_jobs_status_run_after", "jobs", ["status", "run_after"])
    op.create_index("uq_jobs_active_dedupe_key", "jobs", ["dedupe_key"], unique=True,
                    postgresql_where=sa.text("dedupe_key IS NOT NULL AND status IN ('queued', 'running')"))
    op.create_index("uq_jobs_one_queued_recalculate", "jobs", ["job_type"], unique=True,
                    postgresql_where=sa.text("job_type = 'recalculate' AND status = 'queued'"))
    op.create_index("uq_jobs_one_running_recalculate", "jobs", ["job_type"], unique=True,
                    postgresql_where=sa.text("job_type = 'recalculate' AND status = 'running'"))

    op.create_table(
        "claim_paths",
        sa.Column("claim_num", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("model", sa.String(), nullable=False),
        sa.Column("model_version", sa.String(), nullable=False),
        sa.Column("supported", sa.Boolean(), nullable=False),
        sa.Column("as_of_date", sa.Date(), nullable=True),
        sa.Column("rows", sa.JSON(), nullable=False),
        sa.Column("actual", sa.JSON(), nullable=True),
        sa.Column("weights_version", sa.Integer(), nullable=True),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("claim_num", "kind", "model", "model_version", name="claim_paths_pkey"),
        sa.ForeignKeyConstraint(["claim_num"], ["claims.claim_num"], name="claim_paths_claim_num_fkey"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name="claim_paths_job_id_fkey"),
        sa.CheckConstraint("kind IN ('cost', 'complexity')", name="ck_claim_paths_kind"),
    )

    # The API queues, reads and cancels jobs; workers claim and finish them and store paths.
    # Neither deletes: the job history and stored paths stay.
    app = _app_role()
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON jobs TO {app}")
    op.execute(f"GRANT USAGE ON SEQUENCE jobs_id_seq TO {app}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON claim_paths TO {app}")


def downgrade() -> None:
    op.drop_table("claim_paths")                      # its grants go with it
    for name in ("uq_jobs_one_running_recalculate", "uq_jobs_one_queued_recalculate", "uq_jobs_active_dedupe_key",
                 "ix_jobs_status_run_after"):
        op.drop_index(name, table_name="jobs")
    op.drop_table("jobs")
