"""Pin the job profile and reserve at most one call per existing item primary key."""

from alembic import op

revision = "r06_model_execution"
down_revision = "r04_human_review"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE review_jobs ADD COLUMN execution jsonb NOT NULL DEFAULT
        '{"judge_mode": "mock", "model": "fake", "protocol": "none", "version": "mock-v1",
          "prompt_version": "none", "call_limit": 0}'::jsonb,
        ADD CONSTRAINT execution_profile CHECK ((
          jsonb_typeof(execution->'call_limit')='number'
          AND execution->>'call_limit' ~ '^[0-6]$'
          AND execution ?& array['model','version','prompt_version']
          AND ((execution->>'judge_mode'='mock' AND execution->>'protocol'='none'
                AND execution->>'call_limit'='0')
            OR (execution->>'judge_mode'='simulated' AND execution->>'protocol'='openai'))
        ) IS TRUE)
    """)
    op.execute("""
        CREATE FUNCTION protect_execution() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.execution IS DISTINCT FROM OLD.execution THEN
            RAISE EXCEPTION 'immutable execution profile';
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_execution BEFORE UPDATE OF execution ON review_jobs
        FOR EACH ROW EXECUTE FUNCTION protect_execution()
    """)
    op.execute("""
        ALTER TABLE review_items
        ADD COLUMN call_id uuid UNIQUE,
        ADD COLUMN call_version integer,
        ADD COLUMN reserved_at timestamptz,
        ADD COLUMN prompt_hash varchar(64),
        ADD COLUMN call_state varchar NOT NULL DEFAULT 'NONE',
        ADD COLUMN latency_ms double precision CHECK (latency_ms >= 0),
        ADD COLUMN input_tokens integer CHECK (input_tokens >= 0),
        ADD COLUMN output_tokens integer CHECK (output_tokens >= 0),
        ADD CONSTRAINT reservation CHECK (
          (call_state IN ('NONE','SKIPPED') AND call_id IS NULL AND call_version IS NULL
           AND reserved_at IS NULL AND prompt_hash IS NULL)
          OR (call_state IN ('RESERVED','RESPONSE','ERROR','UNKNOWN')
           AND call_id IS NOT NULL AND call_version IS NOT NULL AND call_version > 0
           AND reserved_at IS NOT NULL AND prompt_hash IS NOT NULL AND length(prompt_hash)=64)
        ),
        ADD CONSTRAINT call_outcome CHECK (
          (call_state = 'NONE' OR
           (call_state = 'RESERVED' AND status='PENDING') OR
           (call_state = 'RESPONSE' AND status IN ('SUCCEEDED','FAILED')) OR
           (call_state IN ('ERROR','UNKNOWN','SKIPPED') AND status='FAILED'))
          AND (latency_ms IS NOT NULL) = (call_state IN ('RESPONSE','ERROR'))
          AND (input_tokens IS NULL) = (output_tokens IS NULL)
          AND (input_tokens IS NULL OR call_state='RESPONSE')
        )
    """)


def downgrade() -> None:
    conn = op.get_bind()
    name, schema = conn.exec_driver_sql("SELECT current_database(),current_schema()").one()
    if name != "clauseproof_test" or not schema or not schema.startswith("cp_test_"):
        raise RuntimeError("downgrade restricted to isolated test schemas")
    if conn.exec_driver_sql(
        "SELECT EXISTS (SELECT 1 FROM review_jobs WHERE execution->>'judge_mode'<>'mock')"
    ).scalar_one():
        raise RuntimeError("Cannot discard simulated history")
    op.execute("DROP TRIGGER immutable_execution ON review_jobs")
    op.execute("DROP FUNCTION protect_execution()")
    op.drop_column("review_jobs", "execution")
    for name in (
        "call_id",
        "call_version",
        "reserved_at",
        "prompt_hash",
        "call_state",
        "latency_ms",
        "input_tokens",
        "output_tokens",
    ):
        op.drop_column("review_items", name)
