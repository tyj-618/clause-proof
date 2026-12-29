"""Extend immutable R06 identities and attach micro-CNY accounting to reservations."""

from alembic import op

revision = "r07_controlled"
down_revision = "r06_model_execution"

OFFLINE = """
jsonb_typeof(execution->'call_limit')='number'
AND execution->>'call_limit' ~ '^[0-6]$'
AND execution ?& array['model','version','prompt_version']
AND ((execution->>'judge_mode'='mock' AND execution->>'protocol'='none'
      AND execution->>'call_limit'='0')
  OR (execution->>'judge_mode'='simulated' AND execution->>'protocol'='openai'))
"""
LIVE = """
execution->>'judge_mode'='live' AND execution->>'protocol'='openai'
AND execution->>'model'='glm-5.3' AND execution->>'source' IN ('offline_test','provider')
AND execution->>'run_id' ~ '^[a-z0-9][a-z0-9_-]{0,63}$'
AND execution->>'tree' ~ '^[a-f0-9]{40}$'
AND execution->>'expires' ~ '^[0-9]+$'
AND execution->>'version' ~ '^[0-9a-f]{64}$'
AND execution->>'prompt_version' ~ '^[0-9a-f]{64}$'
AND jsonb_typeof(execution->'call_limit')='number' AND execution->>'call_limit' ~ '^[0-6]$'
AND jsonb_typeof(execution->'budget_micro')='number'
AND execution->>'budget_micro' ~ '^[0-9]{1,7}$'
AND (execution->>'budget_micro')::numeric <= 1000000
"""


def profile(rule):
    op.execute(f"""ALTER TABLE review_jobs DROP CONSTRAINT execution_profile,
    ADD CONSTRAINT execution_profile CHECK (({rule}) IS TRUE)""")


def upgrade():
    profile(f"({OFFLINE}) OR ({LIVE})")
    op.execute("""CREATE UNIQUE INDEX unique_live_run ON review_jobs ((execution->>'run_id'))
    WHERE execution->>'judge_mode'='live'""")
    op.execute("ALTER TABLE review_jobs ADD COLUMN stop_reason varchar(64)")
    op.execute("""ALTER TABLE review_items ADD COLUMN reserve_micro bigint,
    ADD COLUMN dispatched_at timestamptz, ADD COLUMN estimated_micro bigint,
    ADD COLUMN cached_tokens integer,
    ADD CONSTRAINT accounting CHECK (
      (reserve_micro IS NULL AND dispatched_at IS NULL
       AND estimated_micro IS NULL AND cached_tokens IS NULL)
      OR (reserve_micro IS NOT NULL AND reserve_micro > 0 AND call_id IS NOT NULL
          AND ((input_tokens IS NULL AND estimated_micro IS NULL AND cached_tokens IS NULL)
            OR (input_tokens IS NOT NULL
              AND (cached_tokens IS NULL OR cached_tokens BETWEEN 0 AND input_tokens)
              AND (
                (estimated_micro IS NULL AND status='FAILED'
                  AND coalesce(error_code,'') ~ '^(MODEL_MISMATCH|HTTP_[0-9]{3}|TIMEOUT)$')
                OR (estimated_micro IS NOT NULL AND error_code IS DISTINCT FROM 'MODEL_MISMATCH'
                  AND estimated_micro = 8::bigint*input_tokens + 28::bigint*output_tokens
                      - 6::bigint*coalesce(cached_tokens,0))
              )))))""")
    op.execute("""CREATE FUNCTION protect_call() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF OLD.dispatched_at IS NOT NULL AND OLD.dispatched_at IS DISTINCT FROM NEW.dispatched_at
      THEN RAISE EXCEPTION 'dispatch already committed'; END IF;
      IF OLD.reserve_micro IS NOT NULL AND
         (OLD.call_state <> 'RESERVED' OR NEW.call_state NOT IN ('UNKNOWN','RESPONSE','ERROR')
          OR ROW(NEW.reserve_micro,NEW.call_id,NEW.call_version,NEW.prompt_hash,NEW.reserved_at)
          IS DISTINCT FROM ROW(OLD.reserve_micro,OLD.call_id,OLD.call_version,OLD.prompt_hash,
              OLD.reserved_at))
      THEN RAISE EXCEPTION 'immutable call'; END IF;
      RETURN NEW;
    END $$""")
    op.execute("""CREATE TRIGGER single_dispatch BEFORE UPDATE OF dispatched_at
    ON review_items FOR EACH ROW WHEN (OLD.dispatched_at IS NOT NULL)
    EXECUTE FUNCTION protect_call()""")
    op.execute("""CREATE TRIGGER immutable_call BEFORE UPDATE OF call_state,call_id,call_version,
    prompt_hash,reserved_at,input_tokens,output_tokens,cached_tokens,reserve_micro,estimated_micro
    ON review_items FOR EACH ROW EXECUTE FUNCTION protect_call()""")


def downgrade():
    conn = op.get_bind()
    name, schema = conn.exec_driver_sql("SELECT current_database(), current_schema()").one()
    if name != "clauseproof_test" or not schema or not schema.startswith("cp_test_"):
        raise RuntimeError("isolated tests only")
    if conn.exec_driver_sql(
        "SELECT EXISTS(SELECT FROM review_jobs WHERE execution->>'judge_mode'='live')"
    ).scalar_one():
        raise RuntimeError("cannot discard controlled runs")
    op.execute("DROP TRIGGER immutable_call ON review_items")
    op.execute("DROP TRIGGER single_dispatch ON review_items")
    op.execute("DROP FUNCTION protect_call()")
    op.execute("DROP INDEX unique_live_run")
    op.drop_column("review_jobs", "stop_reason")
    for column in ("dispatched_at", "reserve_micro", "estimated_micro", "cached_tokens"):
        op.drop_column("review_items", column)
    profile(OFFLINE)
