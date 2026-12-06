"""Initial schema: claims, and append-only estimates.

The same tables, columns, types, keys, indexes and constraints as the SQLite database this
replaces (backend/db.py), plus:
  - triggers that block UPDATE, DELETE and TRUNCATE on estimates (append-only), and
  - the app role's privileges: read claims, read and add estimates, nothing else.

Revision ID: 0001
Revises:
Create Date: 2026-12-04
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CLAIM_INDEXES = ("adjuster", "employer", "loss_type", "status")


def _app_role() -> str:
    """The app role's name, quoted for SQL (set by backend/migrations/env.py)."""
    return op.get_context().dialect.identifier_preparer.quote(context.config.attributes["app_role"])


def upgrade() -> None:
    op.create_table(
        "claims",
        sa.Column("claim_num", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("is_closed", sa.Boolean(), nullable=False),
        sa.Column("adjuster", sa.String(), nullable=True),
        sa.Column("employer", sa.String(), nullable=True),
        sa.Column("insured_division", sa.String(), nullable=True),
        sa.Column("tier_2", sa.String(), nullable=True),
        sa.Column("loss_type", sa.String(), nullable=True),
        sa.Column("loss_cause", sa.String(), nullable=True),
        sa.Column("loss_nature", sa.String(), nullable=True),
        sa.Column("date_of_injury", sa.Date(), nullable=True),
        sa.Column("injury_year", sa.Integer(), nullable=True),
        sa.Column("closure_date", sa.Date(), nullable=True),
        sa.Column("has_financials", sa.Boolean(), nullable=False),
        sa.Column("total_incurred", sa.Float(), nullable=True),
        sa.Column("period_paid", sa.Float(), nullable=True),
        sa.Column("total_outstanding_reserves", sa.Float(), nullable=True),
        sa.Column("medical_paid", sa.Float(), nullable=True),
        sa.Column("indemnity_paid", sa.Float(), nullable=True),
        sa.Column("days_to_close", sa.Float(), nullable=True),
        sa.Column("legal_flag", sa.Boolean(), nullable=True),
        sa.Column("time_loss_flag", sa.Boolean(), nullable=True),
        sa.PrimaryKeyConstraint("claim_num", name="claims_pkey"),
    )
    for col in CLAIM_INDEXES:
        op.create_index(f"ix_claims_{col}", "claims", [col])

    op.create_table(
        "estimates",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),  # SERIAL
        sa.Column("claim_num", sa.String(), nullable=False),
        sa.Column("complexity_score", sa.Float(), nullable=False),
        sa.Column("subscore_duration", sa.Float(), nullable=False),
        sa.Column("subscore_medical_intensity", sa.Float(), nullable=False),
        sa.Column("subscore_time_loss", sa.Float(), nullable=False),
        sa.Column("subscore_legal", sa.Float(), nullable=False),
        sa.Column("reason_1", sa.String(), nullable=True),
        sa.Column("reason_2", sa.String(), nullable=True),
        sa.Column("reason_3", sa.String(), nullable=True),
        sa.Column("cost_low", sa.Float(), nullable=False),
        sa.Column("cost_median", sa.Float(), nullable=False),
        sa.Column("cost_high", sa.Float(), nullable=False),
        sa.Column("cost_confidence", sa.Float(), nullable=True),
        sa.Column("cost_dollar_year", sa.Integer(), nullable=True),
        sa.Column("cost_mean", sa.Float(), nullable=True),
        sa.Column("cost_model", sa.String(), nullable=True),
        sa.Column("cost_model_version", sa.String(), nullable=True),
        sa.Column("snapshot_day", sa.Integer(), nullable=True),
        sa.Column("cost_details", sa.String(), nullable=True),
        sa.Column("complexity_model", sa.String(), nullable=True),
        sa.Column("complexity_model_version", sa.String(), nullable=True),
        sa.Column("complexity_snapshot_day", sa.Integer(), nullable=True),
        sa.Column("complexity_details", sa.String(), nullable=True),
        sa.Column("group_level", sa.String(), nullable=True),
        sa.Column("group_key", sa.String(), nullable=True),
        sa.Column("weights_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("import_key", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="estimates_pkey"),
        sa.UniqueConstraint("claim_num", "import_key", name="uq_estimate_import"),
        sa.ForeignKeyConstraint(["claim_num"], ["claims.claim_num"], name="estimates_claim_num_fkey"),
    )
    op.create_index("ix_estimates_claim_latest", "estimates", ["claim_num", "id"])

    # Append-only: any UPDATE, DELETE or TRUNCATE statement on estimates fails, for every role.
    # The error is an integrity violation, as SQLite's RAISE(ABORT) trigger gave.
    op.execute(
        "CREATE FUNCTION estimates_append_only() RETURNS trigger LANGUAGE plpgsql AS $$\n"
        "BEGIN\n"
        "    RAISE EXCEPTION 'estimates are append-only' USING ERRCODE = 'restrict_violation';\n"
        "END\n"
        "$$"
    )
    for name, event in (("no_update", "UPDATE"), ("no_delete", "DELETE"), ("no_truncate", "TRUNCATE")):
        op.execute(f"CREATE TRIGGER estimates_{name} BEFORE {event} ON estimates "
                   "FOR EACH STATEMENT EXECUTE FUNCTION estimates_append_only()")

    # The app role gets only what the backend needs. No UPDATE, DELETE or TRUNCATE on estimates,
    # and no writes to claims (loading claims is init-db's job, as the owner role).
    app = _app_role()
    op.execute(f"GRANT USAGE ON SCHEMA public TO {app}")
    op.execute(f"GRANT SELECT ON claims TO {app}")
    op.execute(f"GRANT SELECT, INSERT ON estimates TO {app}")
    op.execute(f"GRANT USAGE ON SEQUENCE estimates_id_seq TO {app}")
    op.execute(f"GRANT SELECT ON alembic_version TO {app}")   # the app checks the schema version at startup


def downgrade() -> None:
    app = _app_role()
    op.execute(f"REVOKE SELECT ON alembic_version FROM {app}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {app}")
    op.drop_index("ix_estimates_claim_latest", table_name="estimates")
    op.drop_table("estimates")                        # its triggers go with it
    op.execute("DROP FUNCTION estimates_append_only()")
    for col in reversed(CLAIM_INDEXES):
        op.drop_index(f"ix_claims_{col}", table_name="claims")
    op.drop_table("claims")
