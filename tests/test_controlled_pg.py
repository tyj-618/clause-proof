"""R07 isolated rollback, concurrency and measured offline runs."""

import json
import os
from contextlib import suppress
from multiprocessing import get_context
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import sessionmaker
from test_bigmodel import payload, permit
from test_execution_pg import Probe, start
from test_resolution_pg import CORRECT, post, read, reply
from test_service_pg import CAP, LAW, expire, race
from test_service_pg import db as db

from clauseproof.service import bigmodel as glm
from clauseproof.service.api import ROOT, create_app
from clauseproof.service.controlled import Controlled, recover, status
from clauseproof.service.db import Item, Job, engine
from clauseproof.service.review import FakeJudge
from clauseproof.service.worker import LostClaim, Worker

pytestmark = pytest.mark.integration


class Meter:
    def __init__(self, db, case="normal"):
        self.db = db
        self.case = case
        self.sent = 0

    def send(self, req):
        assert self.db.kw["bind"].pool.checkedout() == 0
        assert req.headers["authorization"] == "Bearer offline-sentinel"
        self.sent += 1
        if self.case == "rate" and self.sent == 3:
            return httpx.Response(429)
        if self.case == "timeout":
            raise httpx.ReadTimeout("offline-sentinel private")
        data = (
            payload()
            if self.sent == 1
            else payload("uncertain" if self.sent == 2 else "absent", [])
        )
        if self.case == "third-mismatch" and self.sent == 3:
            data["model"] = "another"
        if self.case == "missing":
            del data["usage"]
        if self.case == "business" and self.sent == 1:
            data["choices"][0]["message"]["content"] = "invalid"
        return httpx.Response(200, json=data)

    def worker(self, auth):
        return Controlled(self.db, auth, httpx.MockTransport(self.send))


def measure(db, auth, sent, **extra):
    run = auth["run_id"]
    data = status(db, run)
    path = ROOT + "/" + data["job_id"]
    ws = read(create_app(db), path)
    assert ws["execution"] == auth and ws["usage"] == data["usage"] and ws["cost"] == data["cost"]
    assert ws["job_status"] in ("BUDGET_INFEASIBLE", "PLANNED")
    assert data["usage"]["reserved"] >= sent
    record = dict(
        run_id=run,
        mode="live/offline_test",
        call_limit=auth["call_limit"],
        mock_transport_sends=sent,
        budget_micro=auth["budget_micro"],
        usage=data["usage"],
        cost=data["cost"],
        mandatory=ws["mandatory"],
        completed_reviews=ws["completed_reviews"],
        status=ws["job_status"],
        review_status=ws["review_status"],
        stop_reason=data["stop_reason"],
        real_requests=0,
        real_cost_micro=0,
        **extra,
    )
    print(json.dumps(record))
    if directory := os.getenv("CP_R07_EVIDENCE"):
        with (Path(directory) / (run + ".json")).open("x") as f:
            json.dump(record, f, indent=2)


FIRST = glm.preflight()["binding"]["requests"][LAW.name]["reserve_micro"]


@pytest.mark.parametrize(
    "case,n,stop,known",
    [
        ("normal", 6, None, 6),
        ("rate", 3, "HTTP_429", 2),
        ("timeout", 1, "TIMEOUT", 0),
        ("missing", 1, "UNKNOWN_USAGE", 0),
        ("partial", 1, "BUDGET_LIMIT", 1),
        ("restart", 6, None, 6),
        ("manual", 6, None, 6),
    ],
)
def test_measured(db, case, n, stop, known):
    auth = permit(case, budget_micro=FIRST if case == "partial" else 1_000_000)
    meter = Meter(db, case)
    result = meter.worker(auth).run()
    assert meter.sent == n and result["stop_reason"] == stop
    assert result["usage"] == dict(
        reserved=n,
        responses=known,
        known_input=known * 100,
        known_output=known * 20,
        unknown=n - known,
    )
    cost = result["cost"]
    assert cost["known_cached"] == 40 * known and cost["estimated_micro"] == 1120 * known
    assert (cost["held_micro"] > 0) == (n > known)
    assert cost["remaining_micro"] == auth["budget_micro"] - 1120 * known - cost["held_micro"]
    app = create_app(db)
    path = ROOT + "/" + result["job_id"]
    ws = read(app, path)
    assert ws["mandatory"] == 6 - known + int(known >= 2)
    assert "offline-sentinel" not in str(ws) and "private" not in str(ws)
    if case == "manual":
        reply(post(app, path, None, dict(expected_version=0, max_reviews=1)))
        reply(post(app, path, CAP, CORRECT | dict(expected_version=1), "fix"))
        final = read(app, path, "/final-report")
        assert final["human"] == 1 and final["auto"] == 5 and final["corrected"] == 1
        for field in ("cost", "usage", "execution"):
            assert final[field] == ws[field]
    again = meter.worker(auth).run()
    assert again["job_id"] == result["job_id"] and again["cost"] == cost and meter.sent == n
    measure(db, auth, n, restart_sends=meter.sent - n)


@pytest.mark.parametrize("state", ["RESERVED", "RESPONSE"])
def test_commit_abort(db, state):
    with db.begin() as s:
        s.execute(
            sa.text(f"""
        CREATE FUNCTION reject_call() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN IF NEW.call_state='{state}' THEN RAISE EXCEPTION 'injected failure';
        END IF; RETURN NEW; END $$""")
        )
        s.execute(
            sa.text("""CREATE CONSTRAINT TRIGGER reject_call AFTER UPDATE ON review_items
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION reject_call()""")
        )
    auth = permit("rollback")
    probe = Meter(db)
    result = probe.worker(auth).run()
    assert result["stop_reason"] == "DATABASE_ERROR"
    assert probe.worker(auth).run() == result
    assert result["usage"]["unknown"] == probe.sent == int(state == "RESPONSE")
    assert result["cost"]["held_micro"] == FIRST * probe.sent
    if probe.sent:
        measure(db, auth, probe.sent)


def compete(schema, auth, gate, output):
    pool = engine(test=True, schema=schema)
    try:
        probe = Meter(sessionmaker(pool))
        gate.wait(15)
        result = probe.worker(auth).run()
        output.put((result["job_id"], probe.sent))
    finally:
        pool.dispose()


def test_processes(db):
    with db() as s:
        schema = s.scalar(sa.text("select current_schema()"))
    ctx = get_context("spawn")
    gate = ctx.Barrier(2)
    output = ctx.Queue()
    auth = permit("processes")
    procs = [ctx.Process(target=compete, args=(schema, auth, gate, output)) for _ in range(2)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
        assert p.exitcode == 0
    rows = [output.get(timeout=2) for _ in procs]
    assert rows[0][0] == rows[1][0]
    counts = sorted(n for _, n in rows)
    assert counts == [0, 6]
    measure(db, auth, sum(counts), per_process=counts)


def test_reserve_race_crash(db):
    auth = permit("race", budget_micro=FIRST)
    meter = Meter(db)
    worker = meter.worker(auth)
    token = worker.claim()
    assert not Worker(db, "mock", FakeJudge()).once() and not Probe(db).worker().once()

    def attempt(n):
        try:
            return worker.reserve(token, [LAW, CAP][n])
        except LostClaim:
            return None

    assert sum(bool(v) for v in race(2, attempt)) == 1
    expire(db, token.job_id)
    assert recover(db, "race")
    result = meter.worker(auth).run()
    assert meter.sent == 0 and result["stop_reason"] == "LEASE_EXPIRED"
    assert result["usage"]["unknown"] == 1 and result["cost"]["held_micro"] > 0
    assert read(create_app(db), ROOT + "/" + str(token.job_id))["mandatory"] == 6


def test_takeover_during_transport(db):
    auth = permit("takeover")
    sends = []

    def slow(req):
        assert db.kw["bind"].pool.checkedout() == 0
        sends.append(1)
        expire(db, token.job_id)
        assert recover(db, "takeover")
        return httpx.Response(200, json=payload())

    worker = Controlled(db, auth, httpx.MockTransport(slow))
    token = worker.claim()
    cid = worker.reserve(token, LAW)
    result = worker.dispatch(token, LAW, cid)
    with pytest.raises(LostClaim):
        worker.save(token, LAW, cid, result)
    with pytest.raises(LostClaim):
        worker.reserve(token, CAP)
    assert worker.run()["cost"]["held_micro"] == FIRST and len(sends) == 1


def test_single_dispatch_and_settle(db):
    auth = permit("single", call_limit=1)
    probe = Meter(db)
    worker = probe.worker(auth)
    token = worker.claim()
    cid = worker.reserve(token, LAW)
    result = worker.dispatch(token, LAW, cid)
    with pytest.raises(LostClaim):
        worker.dispatch(token, LAW, cid)
    assert worker.save(token, LAW, cid, result)
    with pytest.raises(LostClaim):
        worker.save(token, LAW, cid, result)
    assert worker.reserve(token, CAP) is None
    final = worker.run()
    assert final["stop_reason"] == "CALL_LIMIT" and final["cost"]["estimated_micro"] == 1120
    assert probe.sent == 1
    with pytest.raises(sa.exc.DBAPIError), db.begin() as s:
        s.get(Job, token.job_id).execution = auth | {"budget_micro": 0}
    with pytest.raises(sa.exc.DBAPIError), db.begin() as s:
        s.get(Item, (token.job_id, LAW.name)).estimated_micro = 0


def test_isolation_and_local_failure(db):
    _, _, jid = start(db)
    meter = Meter(db, "business")
    auth = permit("limited", budget_micro=0)
    assert meter.worker(auth).run()["stop_reason"] == "BUDGET_LIMIT" and meter.sent == 0
    with pytest.raises(PermissionError):
        meter.worker(auth | {"budget_micro": 1_000_000}).run()
    data = meter.worker(permit("business")).run()
    assert data["cost"]["estimated_micro"] == 6720 and meter.sent == 6
    ws = read(create_app(db), ROOT + "/" + data["job_id"])
    assert ws["mandatory"] == 2 and ws["usage"]["responses"] == 6
    law = next(i for i in ws["items"] if i["clause"] == LAW.name)
    assert law["machine"]["error_code"] == "INVALID_BUSINESS"
    assert law["call"]["estimated_micro"] == 1120 and ws["cost"]["unpriced"] == 0
    with db() as s:
        assert s.get(Job, jid).status == "QUEUED"
    with pytest.raises(sa.exc.IntegrityError), db.begin() as s:
        s.get(Item, (jid, LAW.name)).reserve_micro = -1


def test_upgrade_simulated(db):
    app, path, _ = start(db, budget=1)
    assert Probe(db).worker().once()
    reply(post(app, path, CAP, CORRECT))
    before = read(app, path, "/final-report")
    with db.kw["bind"].begin() as conn:
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "r06_model_execution")
        assert conn.exec_driver_sql("SELECT count(call_id) FROM review_items").scalar() == 6
        command.upgrade(cfg, "head")
    assert before == read(app, path, "/final-report")


def test_expiry_and_cleanup(db, monkeypatch):
    from clauseproof.service.controlled import reap_expired

    meter = Meter(db)
    worker = meter.worker(permit("stale"))
    token = worker.claim()
    assert not reap_expired(db)
    expire(db, token.job_id)
    assert reap_expired(db) and not reap_expired(db)
    assert worker.run()["stop_reason"] == "LEASE_EXPIRED" and meter.sent == 0
    auth = permit("expired")
    worker = meter.worker(auth)
    token = worker.claim()
    monkeypatch.setattr("clauseproof.service.controlled.time.time", lambda: auth["expires"])
    worker.execute(token)
    result = status(db, "expired")
    assert result["stop_reason"] == "AUTH_INVALID" and meter.sent == 0
    assert result["status"] == "BUDGET_INFEASIBLE"


def test_after_commit_recovered(db):
    """A01. Reclaim in independent sessions while dispatch is paused after commit."""
    meter = Meter(db)
    worker = meter.worker(permit("reclaimed"))
    token = worker.claim()
    cid = worker.reserve(token, LAW)
    other = sessionmaker(db.kw["bind"])
    snapshot = {}

    @sa.event.listens_for(db, "after_commit", once=True)
    def pause(_):
        with other() as s:
            assert s.get(Item, (token.job_id, LAW.name)).dispatched_at is not None
        expire(other, token.job_id)
        recovered = recover(other, "reclaimed")
        snapshot.update(status(other, "reclaimed"))
        print("after_commit recovered", recovered, "sends", meter.sent, snapshot["stop_reason"])
        assert recovered and meter.sent == 0 and snapshot["stop_reason"] == "LEASE_EXPIRED"

    result = None
    with suppress(LostClaim):
        result = worker.dispatch(token, LAW, cid)
    print("post-recovery sends", meter.sent, "dispatch fenced", result is None)
    with pytest.raises(LostClaim):
        worker.save(token, LAW, cid, result)
    print("late save fenced, held_micro", snapshot["cost"]["held_micro"])
    assert worker.run() == snapshot == status(db, "reclaimed")
    assert snapshot["cost"]["held_micro"] == 103256
    assert meter.sent == 0 and result is None


def test_model_mismatch(db):
    """B01. A different model reports valid counters without a known price."""
    sent = []

    def wrong(req):
        sent.append(1)
        return httpx.Response(200, json=payload() | {"model": "another"})

    worker = Controlled(db, permit("mismatch"), httpx.MockTransport(wrong))
    result = worker.run()
    ws = read(create_app(db), ROOT + "/" + result["job_id"])
    law = next(i for i in ws["items"] if i["clause"] == LAW.name)
    call = law["call"]
    print(
        "sends",
        len(sent),
        "stop_reason",
        result["stop_reason"],
        "usage",
        result["usage"],
        "estimated_micro",
        call["estimated_micro"],
        "cost",
        result["cost"],
    )
    assert result["stop_reason"] == law["machine"]["error_code"] == "MODEL_MISMATCH"
    assert law["machine"]["status"] == "FAILED" and ws["mandatory"] == 6
    assert call["usage_known"] and (
        call["input_tokens"],
        call["output_tokens"],
        call["cached_tokens"],
    ) == (100, 20, 40)
    assert worker.run() == result and len(sent) == 1
    assert call["estimated_micro"] is None
    assert result["cost"]["held_micro"] == 103256 and result["cost"]["remaining_micro"] == 896744
    assert result["cost"]["estimated_micro"] == 0 and result["cost"]["bill_micro"] is None


@pytest.mark.parametrize("fault", ["expired", "short", "owner", "version", "database", "auth"])
def test_marker_gap(db, fault, monkeypatch):
    """A02–A05. Inject only after the marker transaction is durable."""
    meter = Meter(db)
    auth = permit("gap")
    worker = meter.worker(auth)
    token = worker.claim()
    cid = worker.reserve(token, LAW)
    other = sessionmaker(db.kw["bind"])
    injected = []

    @sa.event.listens_for(db, "after_commit", once=True)
    def pause(_):
        with other.begin() as s:
            assert s.get(Item, (token.job_id, LAW.name)).dispatched_at is not None
            job = s.get(Job, token.job_id)
            if fault == "expired":
                job.lease_until = sa.func.clock_timestamp() - sa.text("interval '1 second'")
            if fault == "short":
                job.lease_until = sa.func.clock_timestamp() + sa.text("interval '60 seconds'")
            if fault == "owner":
                job.lease_owner = "replacement"
            if fault == "version":
                job.claim_version += 1
        if fault == "auth":
            monkeypatch.setattr("clauseproof.service.controlled.time.time", lambda: auth["expires"])
        if fault == "database":

            @sa.event.listens_for(db.kw["bind"], "before_cursor_execute", once=True)
            def unavailable(*_):
                raise sa.exc.OperationalError(None, None, RuntimeError("guard offline"))

        injected.append(fault)

    error = {"auth": PermissionError, "database": sa.exc.OperationalError}.get(fault, LostClaim)
    with pytest.raises(error):
        worker.dispatch(token, LAW, cid)
    assert injected == [fault] and meter.sent == 0
    monkeypatch.undo()
    with other() as s:
        item = s.get(Item, (token.job_id, LAW.name))
        assert item.call_id == cid and item.call_state == "RESERVED" and item.status == "PENDING"
        job = s.get(Job, token.job_id)
        assert job.status == "RUNNING" and job.stop_reason is None
        if fault == "owner":
            assert job.lease_owner == "replacement"
        if fault == "version":
            assert job.claim_version == token.version + 1
    if fault != "expired":
        expire(other, token.job_id)
    assert recover(other, "gap")
    result = meter.worker(auth).run()
    assert meter.sent == 0 and result["usage"]["reserved"] == 1
    assert result["stop_reason"] == "LEASE_EXPIRED" and result["cost"]["held_micro"] == 103256
    print("marker gap", fault, "sent", meter.sent, "stop", result["stop_reason"])


@pytest.mark.parametrize(
    "case,error,known,priced",
    [
        ("missing-model", "MODEL_MISMATCH", True, False),
        ("no-usage", "MODEL_MISMATCH", False, False),
        ("truncated", "INCOMPLETE", True, True),
        ("http-no-model", "HTTP_503", True, False),
    ],
)
def test_price_basis(db, case, error, known, priced):
    sent = []

    def respond(req):
        sent.append(1)
        data = payload()
        if case == "truncated":
            data["choices"][0]["finish_reason"] = "length"
        elif case == "no-usage":
            data["model"] = "another"
            del data["usage"]
        else:
            del data["model"]
        return httpx.Response(503 if case == "http-no-model" else 200, json=data)

    worker = Controlled(db, permit(case), httpx.MockTransport(respond))
    result = worker.run()
    assert result["stop_reason"] == error and worker.run() == result and len(sent) == 1
    assert result["usage"]["unknown"] == int(not known)
    assert result["cost"]["unpriced"] == int(not priced)
    assert result["cost"]["held_micro"] == (0 if priced else 103256)
    assert result["cost"]["estimated_micro"] == (1120 if priced else 0)
    ws = read(create_app(db), ROOT + "/" + result["job_id"])
    law = next(i for i in ws["items"] if i["clause"] == LAW.name)
    assert law["machine"]["status"] == "FAILED" and law["machine"]["error_code"] == error
    assert law["call"]["estimated_micro"] == (1120 if priced else None)
    assert law["call"]["usage_known"] is known
    assert law["call"]["input_tokens"] == (100 if known else None)


def test_third_mismatch_manual(db):
    """Two priced responses, one unpriced response, three skipped, five human reviews."""
    auth = permit("third-mismatch")
    meter = Meter(db, "third-mismatch")
    result = meter.worker(auth).run()
    assert meter.sent == 3 and result["stop_reason"] == "MODEL_MISMATCH"
    assert result["usage"] == dict(
        reserved=3, responses=3, known_input=300, known_output=60, unknown=0
    )
    assert result["cost"] == dict(
        estimated_micro=2240,
        held_micro=103440,
        remaining_micro=894320,
        known_cached=120,
        assumed_misses=0,
        unpriced=1,
        bill_micro=None,
    )
    app = create_app(db)
    path = ROOT + "/" + result["job_id"]
    ws = read(app, path)
    calls = {i["clause"]: i["call"] for i in ws["items"]}
    bad = calls["UNCAP_LIABILITY"]
    assert bad["usage_known"] and bad["cached_tokens"] == 40 and bad["estimated_micro"] is None
    assert bad["reserve_micro"] == 103440 and ws["mandatory"] == 5
    assert sum(i["state"] == "SKIPPED" for i in calls.values()) == 3
    assert meter.worker(auth).run() == result and meter.sent == 3
    reply(post(app, path, None, dict(max_reviews=5, expected_version=0)))
    pending = [i for i in read(app, path)["items"] if i["review_status"] == "PENDING"]
    assert len(pending) == 5
    for v, row in enumerate(pending, 1):
        clause = glm.ClauseKey[row["clause"]]
        reply(post(app, path, clause, CORRECT | dict(expected_version=v), clause.name))
    final = read(app, path, "/final-report")
    assert final["human"] == final["corrected"] == 5 and final["auto"] == 1
    assert {i["clause"]: i["call"] for i in final["items"]} == calls
    for key in ("cost", "usage", "execution", "stop_reason"):
        assert final[key] == ws[key] == result[key]
    assert meter.worker(auth).run()["cost"] == result["cost"] and meter.sent == 3
    measure(db, auth, meter.sent, restart_sends=meter.sent - 3, final_calls_unchanged=True)
