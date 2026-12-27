"""Review version, capacity increase and immutable per-job operation receipts."""

from alembic import op

revision = "r04_human_review"
down_revision = "r03_jobs"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE review_jobs
        ADD COLUMN review_version integer NOT NULL DEFAULT 0 CHECK (review_version BETWEEN 0 AND 7),
        ADD COLUMN adjusted_budget integer
          CHECK (adjusted_budget > max_reviews AND adjusted_budget <= 6)
    """)
    op.execute("""
        CREATE TABLE review_operations (
            job_id uuid NOT NULL REFERENCES review_jobs(id),
            idempotency_key varchar(128) NOT NULL,
            request_hash varchar(64) NOT NULL,
            version integer NOT NULL CHECK (version BETWEEN 1 AND 7),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            action varchar NOT NULL,
            clause varchar,
            final_present varchar,
            evidence jsonb NOT NULL,
            note varchar(2000),
            old_budget integer, new_budget integer,
            PRIMARY KEY (job_id, idempotency_key),
            UNIQUE(job_id, version),
            UNIQUE(job_id, clause),
            FOREIGN KEY(job_id, clause) REFERENCES review_items(job_id,clause),
            CHECK (
                (action='ADJUST' AND clause IS NULL AND version=1
                 AND old_budget IS NOT NULL AND new_budget IS NOT NULL
                 AND old_budget>=0 AND new_budget>old_budget AND new_budget<=6
                 AND final_present IS NULL AND note IS NULL)
                OR
                (action IN ('CONFIRM','CORRECT') AND clause IS NOT NULL
                 AND old_budget IS NULL AND new_budget IS NULL
                 AND final_present IS NOT NULL AND final_present IN ('PRESENT','ABSENT')
                 AND (action='CONFIRM' OR (note IS NOT NULL AND length(note)>0)))
            )
        )
    """)


def downgrade() -> None:
    name, schema = op.get_bind().exec_driver_sql("SELECT current_database(),current_schema()").one()
    if name != "clauseproof_test" or not schema or not schema.startswith("cp_test_"):
        raise RuntimeError("downgrade restricted to isolated test schemas")
    # Only formerly infeasible jobs can have an adjustment. Restore their original routes.
    op.execute("""
        UPDATE review_items SET review_route=NULL,
            review_reason=NULLIF(review_reason,'CONFIDENCE')
        WHERE job_id IN (SELECT id FROM review_jobs WHERE adjusted_budget IS NOT NULL)
    """)
    op.execute("""
        UPDATE review_jobs SET status='BUDGET_INFEASIBLE',
            result_summary=jsonb_build_object(
                'mandatory',result_summary->'mandatory','extra',0,'auto',NULL,'human',NULL,
                'shortfall',(result_summary->>'mandatory')::integer-max_reviews)
        WHERE adjusted_budget IS NOT NULL
    """)
    op.drop_table("review_operations")
    op.drop_column("review_jobs", "adjusted_budget")
    op.drop_column("review_jobs", "review_version")
