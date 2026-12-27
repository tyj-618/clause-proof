"""Initial PostgreSQL review queue."""

from alembic import op

revision = "r03_jobs"
down_revision = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE review_jobs (
        id uuid PRIMARY KEY,
        idempotency_key varchar(128) NOT NULL UNIQUE,
        request_hash varchar(64) NOT NULL,
        title varchar(200) NOT NULL,
        contract_text varchar NOT NULL,
        max_reviews integer NOT NULL CHECK (max_reviews BETWEEN 0 AND 6),
        status varchar NOT NULL DEFAULT 'QUEUED'
          CHECK (status IN ('QUEUED','RUNNING','PLANNED','BUDGET_INFEASIBLE','FAILED')),
        lease_owner varchar, lease_until timestamptz,
        claim_version integer NOT NULL DEFAULT 0, attempt_count integer NOT NULL DEFAULT 0,
        result_summary jsonb, error_code varchar,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        finished_at timestamptz
    )
    """)
    op.create_index("ix_review_claim", "review_jobs", ["status", "created_at", "id"])
    op.execute("""
    CREATE TABLE review_items (
        job_id uuid REFERENCES review_jobs(id),
        clause varchar,
        status varchar NOT NULL DEFAULT 'PENDING'
          CHECK (status IN ('PENDING','SUCCEEDED','FAILED')),
        judgment jsonb, review_route varchar, review_reason varchar,
        error_code varchar, completed_at timestamptz,
        PRIMARY KEY (job_id,clause)
    )
    """)


def downgrade() -> None:
    name, schema = (
        op.get_bind().exec_driver_sql("SELECT current_database(), current_schema()").one()
    )
    if name != "clauseproof_test" or not schema or not schema.startswith("cp_test_"):
        raise RuntimeError("downgrade restricted to isolated test schemas")
    op.drop_table("review_items")
    op.drop_table("review_jobs")
