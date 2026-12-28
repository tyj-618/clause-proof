"""Each test migrates a fresh schema on the dedicated test instance."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import sessionmaker
from test_service import BODY, request

from clauseproof.models import ClauseKey, Judgment, Presence
from clauseproof.service.api import ROOT, create_app
from clauseproof.service.db import Item, Job, engine
from clauseproof.service.review import SAMPLE, FakeJudge
from clauseproof.service.worker import LostClaim, Worker

pytestmark = pytest.mark.integration
LAW, CAP, UNCAP, ANTI, TERM, NOTICE = tuple(ClauseKey)
ABSENT = Judgment(Presence.ABSENT, (), 0.8, "", True)


def migrate(conn, down=False):
    name, schema = conn.exec_driver_sql("select current_database(),current_schema()").one()
    if name != "clauseproof_test" or not schema or not schema.startswith("cp_test_"):
        raise RuntimeError("unsafe migration target")
    cfg = Config("alembic.ini")
    cfg.attributes["connection"] = conn
    if down:
        command.downgrade(cfg, "base")
    else:
        command.upgrade(cfg, "head")


@pytest.fixture
def db():
    schema = "cp_test_" + uuid4().hex
    admin = engine(test=True)
    with admin.begin() as conn:
        if conn.exec_driver_sql("select current_database()").scalar_one() != "clauseproof_test":
            raise RuntimeError("unsafe target")
        conn.execute(sa.schema.CreateSchema(schema))
    pool = engine(test=True, schema=schema)
    try:
        with pool.begin() as conn:
            migrate(conn)
        yield sessionmaker(pool)
    finally:
        pool.dispose()
        with admin.begin() as conn:
            if conn.exec_driver_sql("select current_database()").scalar_one() != "clauseproof_test":
                raise RuntimeError("unsafe cleanup")
            conn.execute(sa.schema.DropSchema(schema, cascade=True))
        admin.dispose()


def test_migration(db):
    with db.kw["bind"].begin() as conn:
        print("PostgreSQL", conn.exec_driver_sql("show server_version").scalar())
        for down in [False, True, False]:
            migrate(conn, down)
            names = set(sa.inspect(conn).get_table_names())
            print("downgrade" if down else "upgrade", sorted(names))
            assert names == (
                {"alembic_version"}
                if down
                else {"review_jobs", "review_items", "review_operations", "alembic_version"}
            )
        assert (
            conn.exec_driver_sql("select version_num from alembic_version").scalar_one()
            == "r06_model_execution"
        )


def create(db, key="key", budget=2):
    r = request(create_app(db), key=key, body=BODY | {"max_reviews": budget})
    assert r.status_code == 202 and r.json()["status"] == "QUEUED"
    assert r.headers["Location"] == ROOT + "/" + r.json()["job_id"]
    return UUID(r.json()["job_id"])


def get(db, jid, results=False):
    r = request(create_app(db), "GET", f"{ROOT}/{jid}" + ("/results" if results else ""))
    assert r.status_code == 200
    assert "contract_text" not in r.text and "raw_output" not in r.text
    return r.json()


def expire(db, jid):
    with db.begin() as s:
        s.get(Job, jid).lease_until = sa.func.clock_timestamp() - sa.text("interval '2 seconds'")


def snapshot(db):
    with db() as s:
        return [
            s.execute(sa.select(t.__table__).order_by(*t.__table__.primary_key)).all()
            for t in (Job, Item)
        ]


def race(n, fn):
    gate = Barrier(n, timeout=15)

    def run(i):
        gate.wait()
        return fn(i)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(run, range(n)))


def test_concurrent_submit(db):
    app = create_app(db)
    replies = race(12, lambda i: request(app, body=BODY))
    ids = {r.json()["job_id"] for r in replies}
    print("HTTP", [r.status_code for r in replies], "unique jobs", len(ids))
    assert len(ids) == 1 and all(r.status_code == 202 for r in replies)
    assert sum(r.headers["Idempotency-Replayed"] == "false" for r in replies) == 1
    jobs, items = snapshot(db)
    assert len(jobs) == 1 and len(items) == 6
    jid = ids.pop()
    assert request(app, "GET", ROOT + "/" + jid + "/results").status_code == 409
    assert request(app, "GET", ROOT + "/" + str(uuid4())).status_code == 404
    assert request(app, "GET", "/health").json()["database"] == "ok"
    worker = Worker(db, "w", FakeJudge())
    assert worker.once() and not worker.once()
    before = snapshot(db)
    replay = request(create_app(db), body=dict(reversed(BODY.items())))
    assert replay.json()["job_id"] == jid and replay.json()["status"] == "PLANNED"
    assert request(app, body=BODY | {"max_reviews": 3}).status_code == 409
    assert snapshot(db) == before
    assert str(create(db, "another")) != jid


def test_concurrent_conflict(db):
    app = create_app(db)
    bodies = [BODY | {"contract_text": f"text {i}", "max_reviews": i} for i in range(4)]
    replies = race(4, lambda i: request(app, body=bodies[i]))
    codes = [r.status_code for r in replies]
    print("conflict", codes)
    assert sorted(codes) == [202, 409, 409, 409]
    winner = bodies[codes.index(202)]
    jobs, items = snapshot(db)
    assert len(jobs) == 1 and len(items) == 6
    assert (jobs[0].contract_text, jobs[0].max_reviews) == (
        winner["contract_text"],
        winner["max_reviews"],
    )


def test_racing_workers(db):
    jid = create(db)

    def claim(i):
        return Worker(db, str(i), FakeJudge()).claim()

    winners = [c for c in race(2, claim) if c]
    assert len(winners) == 1 and winners[0].job_id == jid and winners[0].version == 1
    ids = {create(db, "2"), create(db, "3")}
    assert {c.job_id for c in race(2, claim)} == ids
    print("two sessions, one job -> one v1 claim; two jobs -> two distinct claims")


def test_wait_without_transaction(db):
    jid = create(db)
    started, release = Event(), Event()

    class Block(FakeJudge):
        def judge(self, query):
            started.set()
            assert release.wait(15)
            return super().judge(query)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(Worker(db, "w", Block()).once)
        try:
            assert started.wait(10)
            assert db.kw["bind"].pool.checkedout() == 0
            with db.begin() as s:
                job = s.get(Job, jid, with_for_update={"nowait": True})
                assert job.status == "RUNNING" and job.claim_version == 1
                print("blocked judge: 0 connections checked out; independent FOR UPDATE NOWAIT OK")
        finally:
            release.set()
        assert future.result()


@pytest.mark.parametrize("owner", ["same", "different"])
def test_fenced_writes(db, owner):
    jid = create(db)
    a = Worker(db, "same", FakeJudge())
    b = Worker(db, owner, FakeJudge())
    v1 = a.claim()
    expire(db, jid)
    with pytest.raises(LostClaim):
        a.renew(v1)
    v2 = b.claim()
    assert (v1.version, v2.version) == (1, 2)
    b.save(v2, LAW, None)
    before = snapshot(db)
    for action in (
        lambda: a.save(v1, LAW, {}),
        lambda: a.save(v1, CAP, None),
        lambda: a.renew(v1),
        lambda: a.finalize(v1),
        lambda: a.fail(v1),
    ):
        with pytest.raises(LostClaim):
            action()
        assert snapshot(db) == before
    print(owner, "owner: v1 -> v2, all 5 stale writes rejected; snapshots identical")
    b.fail(v2)
    with pytest.raises(LostClaim):
        a.fail(v1)
    assert get(db, jid)["status"] == "FAILED" and b.claim() is None


class Count(FakeJudge):
    def __init__(self):
        super().__init__()
        self.calls = []

    def judge(self, query):
        self.calls.append(query.clause)
        return super().judge(query)


def test_process_exit_after_two(db):
    jid = create(db)
    with db() as session:
        schema = session.scalar(sa.select(sa.func.current_schema()))
    code = """
import sys,os
from sqlalchemy.orm import sessionmaker
from clauseproof.models import ClauseKey
from clauseproof.service.db import engine
from clauseproof.service.review import FakeJudge
from clauseproof.service.worker import Worker
class Crash(Worker):
    def save(self,token,clause,data):
        super().save(token,clause,data)
        if clause is ClauseKey.CAP_ON_LIABILITY:
            os._exit(73)
Crash(sessionmaker(engine(True,sys.argv[1])),"first",
      FakeJudge({ClauseKey.CAP_ON_LIABILITY:None})).once()
"""
    p = subprocess.run([sys.executable, "-c", code, schema], timeout=20)
    assert p.returncode == 73
    before = get(db, jid)
    assert (before["success_items"], before["failed_items"], before["completed_items"]) == (1, 1, 2)
    expire(db, jid)
    judge = Count()
    assert Worker(db, "second", judge).once()
    assert judge.calls == [UNCAP, ANTI, TERM, NOTICE]
    result = get(db, jid, True)
    assert len(result["items"]) == 6 and result["status"] == "PLANNED"
    assert result["failed_items"] == 1 and result["summary"]["auto"] == 4
    assert snapshot(db)[0][0].claim_version == 2
    print(
        "process exit",
        p.returncode,
        "saved 1 success + 1 failure; recovered calls",
        len(judge.calls),
        result["summary"],
    )


class Interrupted(Worker):
    def finalize(self, token):
        raise InterruptedError


@pytest.mark.parametrize("attempts", [1, 3])
def test_plan_only(db, attempts):
    jid = create(db)
    judge = Count()
    with pytest.raises(InterruptedError):
        Interrupted(db, "first", judge, attempts=attempts).once()
    assert len(judge.calls) == 6 and get(db, jid)["status"] == "RUNNING"
    expire(db, jid)
    second = Count()
    Worker(db, "second", second, attempts=attempts).once()
    assert not second.calls and get(db, jid, True)["status"] == "PLANNED"
    print("attempt limit", attempts, "saved 6, recovery calls 0, PLANNED")


def test_attempt_limit(db):
    jid = create(db)
    w = Worker(db, "w", FakeJudge(), attempts=2)
    for v in (1, 2):
        assert w.claim().version == v
        expire(db, jid)
    assert w.claim() is None and w.claim() is None
    r = get(db, jid, True)
    assert r["status"] == "FAILED" and r["error_code"] == "ATTEMPTS_EXHAUSTED"
    assert r["summary"] is None and r["completed_items"] == 0
    print("two expired claims", r["status"], r["error_code"])


def test_unexpected_error(db):
    class Broken(FakeJudge):
        def judge(self, query):
            raise RuntimeError("hidden internal detail")

    jid = create(db)
    w = Worker(db, "w", Broken())
    w.once()
    assert w.claim() is None
    assert get(db, jid)["error_code"] == "EXECUTION_ERROR"


def test_transaction_rollback(db):
    # Raise inside PostgreSQL after two physical writes, not before a mocked flush.
    def trigger(action, predicate):
        with db.begin() as session:
            session.execute(
                sa.text(f"""
              CREATE FUNCTION break_write() RETURNS trigger LANGUAGE plpgsql AS $$
              BEGIN
                IF (SELECT count(*) FROM review_items WHERE {predicate})=2 THEN
                    RAISE EXCEPTION 'injected third write failure';
                END IF;
                RETURN NEW;
              END $$
            """)
            )
            session.execute(
                sa.text(f"""CREATE TRIGGER fail_third BEFORE {action} ON review_items
                FOR EACH ROW EXECUTE FUNCTION break_write()""")
            )

    def remove_trigger():
        with db.begin() as session:
            session.execute(sa.text("DROP TRIGGER fail_third ON review_items"))
            session.execute(sa.text("DROP FUNCTION break_write()"))

    trigger("INSERT", "true")
    r = request(create_app(db), body=BODY)
    assert r.status_code == 503 and "injected" not in r.text
    assert snapshot(db) == [[], []]
    remove_trigger()
    jid = create(db)
    w = Interrupted(db, "w", FakeJudge())
    token = w.claim()
    with pytest.raises(InterruptedError):
        w.execute(token)
    before = snapshot(db)
    trigger("UPDATE", "review_route IS NOT NULL")
    with pytest.raises(sa.exc.DBAPIError) as ex:
        Worker(db, "w", FakeJudge()).finalize(token)
    assert "injected third write failure" in str(ex.value.orig)
    assert snapshot(db) == before and get(db, jid)["status"] == "RUNNING"
    remove_trigger()
    Worker(db, "w", FakeJudge()).finalize(token)
    assert get(db, jid)["status"] == "PLANNED"
    print("third insert: zero jobs/items; third plan update: identical snapshot; retry OK")


@pytest.mark.parametrize("budget,forced", [(2, 1), (2, 3), (0, 0), (0, 1), (6, 1)])
def test_budget(db, budget, forced):
    script = {}
    if forced == 0:
        script[CAP] = ABSENT
    if forced == 3:
        script[TERM] = Judgment(Presence.PRESENT, (SAMPLE, "missing quote"), 1, "", True)
        script[UNCAP] = None
    jid = create(db, budget=budget)
    worker = Worker(db, "w", FakeJudge(script))
    assert worker.once() and worker.claim() is None
    r = get(db, jid, True)
    assert r["completed_items"] == 6 and r["judge_mode"] == "mock"
    rows = {i["clause"]: i for i in r["items"]}
    assert len(rows) == 6
    law = rows[LAW.name]
    span = law["spans"][0]
    assert BODY["contract_text"][span["start"] : span["end"]] == span["quote"] == SAMPLE
    stats = r["summary"]
    assert stats["mandatory"] == forced and stats["extra"] == max(0, budget - forced)
    assert stats["shortfall"] == max(0, forced - budget)
    if forced > budget:
        assert r["status"] == "BUDGET_INFEASIBLE"
        assert stats["human"] is None and stats["auto"] is None
        assert all(i["review_route"] is None for i in rows.values())
        if forced == 3:
            assert rows[TERM.name]["review_reason"] == "mixed_invalid"
            assert rows[UNCAP.name]["error_code"] == "MODEL_FAILURE"
            assert r["success_items"] == 5
    else:
        assert r["status"] == "PLANNED"
        assert stats["human"] == budget and stats["auto"] == 6 - budget
        assert sum(i["review_route"] == "to_human" for i in rows.values()) == budget
        assert sum(i["review_route"] == "auto_pass" for i in rows.values()) == 6 - budget
        if budget == 2:
            assert rows[ANTI.name]["initial_route"] == "auto_pass"
            assert rows[ANTI.name]["review_reason"] == "CONFIDENCE"
            assert rows[CAP.name]["review_reason"] == "uncertain"
    print("budget", budget, r["status"], stats)


def test_expire_during_judge(db):
    jid = create(db)

    class Slow(FakeJudge):
        def judge(self, query):
            expire(db, jid)
            return super().judge(query)

    assert not Worker(db, "slow", Slow()).once()
    assert get(db, jid)["completed_items"] == 0
    assert Worker(db, "replacement", FakeJudge()).once()
    assert get(db, jid)["status"] == "PLANNED"
    print("expired during call: discarded return, no failure written; replacement planned")
