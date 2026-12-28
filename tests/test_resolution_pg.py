"""R04 contracts on PostgreSQL. Optional evidence only contains synthetic inputs."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_service import BODY, request
from test_service_pg import ABSENT, ANTI, CAP, LAW, TERM, UNCAP, Count, migrate, race, snapshot
from test_service_pg import db as db

from clauseproof.models import ClauseKey, Judgment, Presence
from clauseproof.service.api import ROOT, create_app
from clauseproof.service.db import Item, Job, Operation
from clauseproof.service.review import SAMPLE
from clauseproof.service.worker import Worker

pytestmark = pytest.mark.integration
CONFIRM = dict(expected_version=0, action="CONFIRM")
CORRECT = dict(expected_version=0, action="CORRECT", present="ABSENT", note="Checked absent")
ADJUST = dict(expected_version=0, max_reviews=3)


def evidence(name, data):
    if folder := os.environ.get("CP_R04_EVIDENCE"):
        with (Path(folder) / name).open("x") as f:
            json.dump(data, f, indent=2, ensure_ascii=False, default=str)


def start(db, budget=2, script=None, text=None, key="create", run=True):
    app = create_app(db)
    body = BODY | {"max_reviews": budget}
    if text is not None:
        body["contract_text"] = text
    res = request(app, body=body, key=key)
    assert res.status_code == 202
    judge = Count()
    judge.script = script or {}
    if run:
        assert Worker(db, "mock", judge).once()
        assert len(judge.calls) == 6
    return app, res.headers["Location"], judge


def read(app, path, suffix="/review", code=200):
    r = request(app, "GET", path + suffix)
    assert r.status_code == code, r.text
    return r.json()


def post(app, path, c, data, key="op"):
    suffix = f"/items/{c.name}/resolution" if c else "/budget-adjustments"
    return request(app, url=path + suffix, key=key, body=data)


def reply(r):
    assert r.status_code == 200, r.text
    return dict(http=r.status_code, replay=r.headers["Idempotency-Replayed"], receipt=r.json())


def state(db):
    with db() as s:
        versions = list(s.scalars(sa.select(Job.review_version).order_by(Job.id)))
        ops = list(s.scalars(sa.select(Operation).order_by(Operation.version)))
        return dict(
            versions=versions,
            decisions=sum(o.clause is not None for o in ops),
            adjustments=sum(o.action == "ADJUST" for o in ops),
            actions=[(o.action, o.clause, o.version) for o in ops],
        )


def machine_snapshot(db):
    jobs, rows = snapshot(db)
    return (
        [(j.id, j.max_reviews, j.request_hash, j.contract_text, j.claim_version) for j in jobs],
        [(i.clause, i.status, i.judgment, i.error_code, i.completed_at) for i in rows],
    )


def test_normal(db):
    app, path, judge = start(db)
    before = machine_snapshot(db)
    initial = read(app, path)
    assert initial["pending_reviews"] == 2 and initial["review_status"] == "PENDING_REVIEW"
    assert initial["contract_text"] == BODY["contract_text"]
    read(app, path, "/final-report", 409)
    assert post(app, path, LAW, CONFIRM).status_code == 409
    assert post(app, path, CAP, CONFIRM).status_code == 409
    assert post(app, path, None, ADJUST).status_code == 409
    first = reply(post(app, path, ANTI, CONFIRM))
    assert first["replay"] == "false" and first["receipt"]["review_version"] == 1
    assert post(app, path, ANTI, CONFIRM | {"expected_version": 1}, "new").status_code == 409
    assert post(app, path, CAP, CONFIRM).json()["detail"] == "idempotency_conflict"
    assert post(app, path, ANTI, CONFIRM | {"expected_version": 1}).status_code == 409
    current = snapshot(db)
    assert post(app, path, CAP, CORRECT, "second").json()["detail"] == "stale_version"
    assert snapshot(db) == current
    fix = CORRECT | dict(
        expected_version=1,
        present="PRESENT",
        note="Synthetic citation",
        evidence=[dict(start=2, end=55, quote=SAMPLE)],
    )
    second = reply(post(app, path, CAP, fix, "second"))
    done = read(app, path)
    assert done["pending_reviews"] == 0 and done["review_status"] == "COMPLETED"
    report = read(app, path, "/final-report")
    assert report == read(app, path, "/final-report") and "contract_text" not in report
    assert len(report["items"]) == 6 and report["review_version"] == 2
    assert (report["human"], report["auto"], report["confirmed"], report["corrected"]) == (
        2,
        4,
        1,
        1,
    )
    rows = {i["clause"]: i for i in report["items"]}
    assert rows[CAP.name]["final_source"] == "HUMAN_CORRECTED"
    assert rows[CAP.name]["final_evidence"] == fix["evidence"]
    assert rows[ANTI.name]["final_source"] == "HUMAN_CONFIRMED"
    assert rows[LAW.name]["final_source"] == "AUTO"
    retry = reply(post(app, path, ANTI, CONFIRM))
    assert retry == first | {"replay": "true"}
    assert machine_snapshot(db) == before and len(judge.calls) == 6
    assert read(app, path)["review_version"] == 2
    evidence(
        "demo-normal.json",
        dict(
            initial=initial,
            confirm=first,
            correct=second,
            retry=retry,
            report=report,
            db=state(db),
            additional_calls=len(judge.calls) - 6,
        ),
    )


def test_adjust(db):
    app, path, judge = start(db, 1, {UNCAP: None})
    before = machine_snapshot(db)
    blocked = read(app, path)
    assert blocked["review_status"] == "BUDGET_REQUIRED" and blocked["shortfall"] == 1
    assert blocked["required_reviews"] is None and blocked["pending_reviews"] is None
    read(app, path, "/final-report", 409)
    assert post(app, path, ANTI, CORRECT).status_code == 409
    previous = snapshot(db)
    for n in (0, 1, 7, True, 3.0):
        assert post(app, path, None, ADJUST | {"max_reviews": n}).status_code == 422
        assert snapshot(db) == previous
    adj = reply(post(app, path, None, ADJUST))
    plan = read(app, path)
    assert (plan["job_status"], plan["max_reviews"], plan["effective_max_reviews"]) == (
        "PLANNED",
        1,
        3,
    )
    assert (plan["mandatory"], plan["extra"], plan["required_reviews"]) == (2, 1, 3)
    assert read(app, path, "/results")["summary"]["auto"] == 3
    assert post(app, path, UNCAP, CORRECT).json()["detail"] == "idempotency_conflict"
    assert post(app, path, None, ADJUST | {"expected_version": 1}, "more").status_code == 409
    assert post(app, path, UNCAP, CONFIRM | {"expected_version": 1}, "bad").status_code == 409
    assert request(app, key="create", body=BODY | {"max_reviews": 1}).headers["Location"] == path
    assert request(app, key="create", body=BODY | {"max_reviews": 3}).status_code == 409
    decisions = [
        reply(post(app, path, c, b | {"expected_version": v}, str(v)))
        for v, (c, b) in enumerate([(UNCAP, CORRECT), (ANTI, CONFIRM), (CAP, CORRECT)], 1)
    ]
    report = read(app, path, "/final-report")
    assert report["review_version"] == 4 and report["auto"] == report["human"] == 3
    assert report["corrected"] == 2
    assert reply(post(app, path, None, ADJUST)) == adj | {"replay": "true"}
    assert (
        state(db)["adjustments"] == 1 and machine_snapshot(db) == before and len(judge.calls) == 6
    )
    evidence(
        "demo-budget.json",
        dict(
            blocked=blocked,
            adjustment=adj,
            planned=plan,
            decisions=decisions,
            report=report,
            db=state(db),
            additional_calls=len(judge.calls) - 6,
        ),
    )


def test_states_and_missing(db):
    app, path, judge = start(db, run=False)
    assert read(app, path)["review_status"] == "NOT_READY"
    assert post(app, path, CAP, CORRECT).status_code == 409
    w = Worker(db, "w", judge)
    claim = w.claim()
    assert read(app, path)["review_status"] == "NOT_READY"
    assert post(app, path, CAP, CORRECT).status_code == 409
    w.fail(claim)
    assert read(app, path)["review_status"] == "UNAVAILABLE"
    read(app, path, "/final-report", 409)
    assert post(app, path, CAP, CORRECT).status_code == 409
    assert post(app, ROOT + "/" + str(uuid4()), CAP, CORRECT).status_code == 404


def test_zero_and_corruption(db):
    app, path, _ = start(db, 0, {CAP: ABSENT})
    assert read(app, path)["review_status"] == "COMPLETED"
    assert read(app, path, "/final-report")["auto"] == 6
    for change in ("summary", "route", "missing"):
        with db.begin() as s:
            job = s.scalar(sa.select(Job))
            row = s.get(Item, (job.id, LAW.name))
            if change == "summary":
                job.result_summary = job.result_summary | {"auto": 5}
            elif change == "route":
                job.result_summary = job.result_summary | {"auto": 6}
                row.review_route = None
            else:
                s.delete(row)
        read(app, path, "/final-report", 409)


def test_unicode_duplicate_and_wrong_offsets(db):
    quote = "中文🙂\n\u2028end"
    text = quote + " | " + quote
    app, path, _ = start(db, 1, text=text)

    def fix(start, end, q=quote):
        return CORRECT | dict(present="PRESENT", evidence=[dict(quote=q, start=start, end=end)])

    for a, b in [(1, 1 + len(quote)), (0, 0), (4, 2), (0, 1000), (3, 6)]:
        assert post(app, path, CAP, fix(a, b)).status_code == 422
    selected = fix(len(quote) + 3, len(text))
    assert reply(post(app, path, CAP, selected))["receipt"]["evidence"] == selected["evidence"]
    rows = read(app, path, "/final-report")["items"]
    assert (
        next(i for i in rows if i["clause"] == CAP.name)["final_evidence"] == selected["evidence"]
    )


def test_mixed_and_normalized(db):
    text = "X   Y"
    app, path, _ = start(
        db,
        3,
        {
            LAW: Judgment(Presence.PRESENT, ("X Y",), 0.1, "", True),
            TERM: Judgment(Presence.PRESENT, ("X", "bad"), 0.99, "", True),
        },
        text,
    )
    assert post(app, path, TERM, CONFIRM).status_code == 409
    fixed = CORRECT | dict(present="PRESENT", evidence=[dict(start=0, end=1, quote="X")])
    reply(post(app, path, TERM, fixed))
    reply(post(app, path, LAW, CONFIRM | {"expected_version": 1}, "law"))
    reply(post(app, path, CAP, CORRECT | {"expected_version": 2}, "cap"))
    rows = read(app, path, "/final-report")["items"]
    span = next(i for i in rows if i["clause"] == LAW.name)["final_evidence"][0]
    assert (span["quote"], span["original_text"], span["matched"]) == ("X Y", text, "normalized")


def test_isolation(db):
    app, a, _ = start(db, 1, text="first")
    _, b, _ = start(db, 1, text="other", key="second")
    change = CORRECT | dict(present="PRESENT", evidence=[dict(start=0, end=5, quote="first")])
    reply(post(app, a, CAP, change))
    assert post(app, b, CAP, change).status_code == 422
    assert read(app, b)["completed_reviews"] == 0
    assert reply(post(app, b, CAP, CORRECT))["receipt"]["final_present"] == "ABSENT"
    assert state(db)["versions"] == [1, 1]


@contextmanager
def listen(db, event, fn):
    pool = db.kw["bind"]
    sa.event.listen(pool, event, fn)
    try:
        yield
    finally:
        sa.event.remove(pool, event, fn)


def compete(db, app, path, commands):
    # Both real server connections must reach the lock before either can proceed.
    gate = Barrier(len(commands), timeout=10)
    pids = set()

    def sync(conn, cursor, sql, *args):
        if "FOR UPDATE" in sql:
            pids.add(cursor.connection.info.backend_pid)
            gate.wait()

    with listen(db, "before_cursor_execute", sync):
        replies = race(len(commands), lambda i: post(app, path, *commands[i]))
    assert len(pids) == len(commands)
    results = [
        reply(r) if r.status_code == 200 else dict(http=r.status_code, error=r.json())
        for r in replies
    ]
    print("independent sessions", len(pids), "HTTP", [r.status_code for r in replies], state(db))
    return dict(database_sessions=len(pids), responses=results, db=state(db))


def test_concurrent_replays_and_versions(db):
    app, path, _ = start(db, 3)
    same = compete(db, app, path, [(ANTI, CONFIRM, "one")] * 2)
    a, b = same["responses"]
    assert {a["replay"], b["replay"]} == {"true", "false"} and a["receipt"] == b["receipt"]
    assert same["db"]["decisions"] == 1 and same["db"]["versions"] == [1]
    extra = next(i for i in read(app, path)["items"] if i["can_confirm"])
    other = ClauseKey[extra["clause"]]
    commands = [
        (CAP, CORRECT | {"expected_version": 1}, "two"),
        (other, CONFIRM | {"expected_version": 1}, "three"),
    ]
    different = compete(db, app, path, commands)
    codes = [r["http"] for r in different["responses"]]
    assert sorted(codes) == [200, 409] and different["db"]["decisions"] == 2
    assert different["responses"][codes.index(409)]["error"]["detail"] == "stale_version"
    c, body, key = commands[codes.index(409)]
    latest = read(app, path)["review_version"]
    assert latest == 2
    refreshed = reply(post(app, path, c, body | {"expected_version": latest}, key))
    retry = reply(post(app, path, ANTI, CONFIRM, "one"))
    assert retry["receipt"] == a["receipt"] and retry["replay"] == "true"
    assert state(db)["versions"] == [3] and state(db)["decisions"] == 3
    evidence(
        "demo-concurrency.json",
        dict(
            same=same,
            different=different,
            refreshed=refreshed,
            lost_response_retry=retry,
            final_db=state(db),
        ),
    )


@pytest.mark.parametrize("shared", [True, False])
def test_conflicting_writes(db, shared):
    app, path, _ = start(db, 1)
    choices = [
        (CAP, CORRECT | {"note": note}, "a" if shared else note) for note in ["first", "second"]
    ]
    race_result = compete(db, app, path, choices)
    codes = [r["http"] for r in race_result["responses"]]
    assert sorted(codes) == [200, 409]
    assert race_result["responses"][codes.index(409)]["error"]["detail"] == (
        "idempotency_conflict" if shared else "stale_version"
    )
    with db() as s:
        op = s.scalars(sa.select(Operation)).one()
        assert op.note == choices[codes.index(200)][1]["note"] and op.version == 1


@pytest.mark.parametrize("same", [True, False])
def test_concurrent_budgets(db, same):
    app, path, _ = start(db, 1, {LAW: None, UNCAP: None})
    before = snapshot(db)
    assert post(app, path, None, ADJUST | {"max_reviews": 2}, "a").status_code == 422
    assert snapshot(db) == before and state(db)["adjustments"] == 0
    cmd = (None, ADJUST, "a")
    other = cmd if same else (None, ADJUST | {"max_reviews": 4}, "b")
    result = compete(db, app, path, [cmd, other])
    assert sorted(r["http"] for r in result["responses"]) == ([200, 200] if same else [200, 409])
    assert result["db"]["adjustments"] == 1 and result["db"]["versions"] == [1]
    won = next(r["receipt"] for r in result["responses"] if r["http"] == 200)
    assert read(app, path)["effective_max_reviews"] == won["new_budget"]
    if not same:
        evidence("concurrent-budget.json", result)
    if same:
        a, b = result["responses"]
        assert a["receipt"] == b["receipt"] and a["replay"] != b["replay"]


@pytest.mark.parametrize("adjust", [False, True])
def test_rollback(db, adjust):
    app, path, _ = start(db, 0 if adjust else 1)
    before = snapshot(db)
    with db.begin() as s:
        condition = "(SELECT count(*) FROM review_items WHERE review_route IS NOT NULL)=2"
        if adjust:
            timing = "BEFORE UPDATE ON review_items"
        else:
            # Deferred receipt failure at commit, after the version and decision are visible.
            timing = "AFTER INSERT ON review_operations DEFERRABLE INITIALLY DEFERRED"
            condition = """(SELECT count(*) FROM review_operations)=1 AND
                     (SELECT review_version FROM review_jobs)=1"""
        s.execute(
            sa.text(f"""
           CREATE FUNCTION abort_write() RETURNS trigger LANGUAGE plpgsql AS $$
           BEGIN
             IF {condition} THEN RAISE EXCEPTION 'private injection'; END IF;
             RETURN NEW;
           END $$
        """)
        )
        kind = "" if adjust else "CONSTRAINT"
        s.execute(
            sa.text(f"""CREATE {kind} TRIGGER abort_op {timing}
                          FOR EACH ROW EXECUTE FUNCTION abort_write()""")
        )

    def send():
        return post(app, path, None, ADJUST) if adjust else post(app, path, CAP, CORRECT)

    r = send()
    assert r.status_code == 503 and r.json() == {"detail": "Database unavailable"}
    assert before == snapshot(db) and state(db)["actions"] == []
    print("rollback", "third route" if adjust else "deferred receipt", r.status_code, state(db))
    with db.begin() as s:
        table = "review_items" if adjust else "review_operations"
        s.execute(sa.text(f"DROP TRIGGER abort_op ON {table}"))
    assert reply(send())["receipt"]["review_version"] == 1


def test_progress_projection(db):
    app, path, _ = start(db)
    statements = []

    def capture(conn, cursor, sql, *args):
        statements.append(sql)

    with listen(db, "before_cursor_execute", capture):
        data = read(app, path, "")
    assert data["completed_items"] == data["success_items"] == 6 and data["failed_items"] == 0
    assert len(statements) == 1
    sql = statements[0].lower()
    assert "contract_text" not in sql and "judgment" not in sql and "count(" in sql
    print("progress SQL", sql)
    evidence("progress-sql.json", dict(sql=sql, progress=data))


def test_concurrent_report(db):
    app, path, _ = start(db, 1)
    held, waiting = Event(), Event()

    def after(conn, cursor, sql, *args):
        if "FOR SHARE" in sql:
            held.set()
            assert waiting.wait(10)

    def before(conn, cursor, sql, *args):
        if "FOR UPDATE" in sql:
            waiting.set()

    with (
        listen(db, "after_cursor_execute", after),
        listen(db, "before_cursor_execute", before),
        ThreadPoolExecutor(2) as pool,
    ):
        old = pool.submit(read, app, path, "/final-report", 409)
        assert held.wait(10)
        commit = pool.submit(post, app, path, CAP, CORRECT)
        assert old.result(timeout=15)["detail"] == "report_not_ready"
        assert reply(commit.result(timeout=15))["receipt"]["review_version"] == 1
    report = read(app, path, "/final-report")
    assert report["review_version"] == 1 and report["corrected"] == 1 and len(report["items"]) == 6
    print("concurrent final report: locked v0 409, committed v1 200 with 6 results")


def test_upgrade_populated(db):
    from alembic import command
    from alembic.config import Config

    app, planned, _ = start(db)
    _, blocked, _ = start(db, 0, key="blocked")
    _, failed, judge = start(db, key="failed", run=False)
    worker = Worker(db, "w", judge)
    worker.fail(worker.claim())
    machine_before = machine_snapshot(db)
    reply(post(app, blocked, None, ADJUST))
    reply(post(app, planned, ANTI, CONFIRM))
    with db.kw["bind"].begin() as conn:
        name, schema = conn.exec_driver_sql("SELECT current_database(), current_schema()").one()
        assert name == "clauseproof_test" and schema.startswith("cp_test_")
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "r03_jobs")
        assert set(sa.inspect(conn).get_table_names()) == {
            "review_items",
            "review_jobs",
            "alembic_version",
        }
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar() == "r03_jobs"
        )

        def legacy():
            return (
                conn.exec_driver_sql("""SELECT id,title,contract_text,request_hash,max_reviews,
                status,result_summary FROM review_jobs ORDER BY id""").all(),
                conn.exec_driver_sql("SELECT * FROM review_items ORDER BY job_id,clause").all(),
            )

        before = legacy()
        assert len(before[1]) == 18
        command.upgrade(cfg, "r04_human_review")
        assert legacy() == before
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar()
            == "r04_human_review"
        )
        migrate(conn)
    assert machine_before == machine_snapshot(db)
    assert state(db)["versions"] == [0, 0, 0] and state(db)["actions"] == []
    for path, status in [
        (planned, "PENDING_REVIEW"),
        (blocked, "BUDGET_REQUIRED"),
        (failed, "UNAVAILABLE"),
    ]:
        assert read(app, path)["review_status"] == status
    print(
        "populated r03_jobs -> r04_human_review: unchanged 3 jobs and 18 items; decisions cleared"
    )


def test_invalid_machine_evidence_requires_correction(db):
    app, path, _ = start(db, 2, {LAW: Judgment(Presence.PRESENT, ("not in text",), 1, "", True)})
    assert post(app, path, LAW, CONFIRM).json()["detail"] == "correction_required"
    invalid = CORRECT | dict(present="PRESENT", evidence=[dict(start=0, end=53, quote=SAMPLE)])
    assert post(app, path, LAW, invalid).json()["detail"] == "invalid_evidence_interval"
    reply(post(app, path, LAW, CORRECT))
    reply(post(app, path, CAP, CORRECT | {"expected_version": 1}, "finish"))
    assert read(app, path, "/final-report")["corrected"] == 2
