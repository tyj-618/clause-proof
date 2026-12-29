"""CP-R06 on real isolated PostgreSQL. All HTTP model sends terminate in Probe."""

import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from test_resolution_pg import CORRECT, post, read, reply
from test_service import BODY, request
from test_service_pg import CAP, LAW, UNCAP, expire, migrate, race
from test_service_pg import db as db

from clauseproof.models import ClauseKey
from clauseproof.service.api import create_app
from clauseproof.service.db import Item, Job
from clauseproof.service.review import FakeJudge
from clauseproof.service.simulation import Profile, Simulation, fixture
from clauseproof.service.worker import LostClaim, Worker, query_for

pytestmark = pytest.mark.integration
SIM = Profile("simulated", 6)


class Probe:
    def __init__(self, db, profile=SIM, cases=None, block=False):
        self.db = db
        self.profile = profile
        self.cases = cases or {}
        self.sent = Counter()
        self.entered, self.release = Event(), Event()
        self.block = block

    def handle(self, req):
        prompt = json.loads(req.content)["messages"][1]["content"]
        clause = next(c for c in ClauseKey if prompt.startswith(f"请核查以下合同中的「{c.value}」"))
        self.sent[clause] += 1
        if self.block and clause == LAW:
            self.entered.set()
            assert self.release.wait(12)
        return fixture(req, self.cases.get(clause, self.profile.scenario))

    def worker(self, owner="worker", attempts=3):
        judge = Simulation(self.profile, httpx.MockTransport(self.handle))
        return Worker(self.db, owner, judge, attempts=attempts)


def start(db, profile=SIM, budget=2, key="job"):
    app = create_app(db, profile)
    response = request(app, key=key, body=BODY | {"max_reviews": budget})
    assert response.status_code == 202
    assert response.json()["execution"] == profile.identity
    return app, response.headers["Location"], UUID(response.json()["job_id"])


def measure(name, app, path, probe, expected):
    data = read(app, path)
    raw = read(app, path, "/results")
    progress = read(app, path, "")
    assert raw["usage"] == data["usage"] == progress["usage"]
    usage = data["usage"]
    items = data["items"]
    states = Counter(i["call"]["state"] for i in items)
    assert len(items) == 6 and all(v == 1 for v in probe.sent.values())
    assert sum(i["call"]["call_id"] is not None for i in items) == usage["reserved"]
    assert sum(i["call"]["usage_known"] for i in items) == usage["reserved"] - usage["unknown"]
    stats = dict(
        name=name,
        judge_mode=data["judge_mode"],
        clauses=len(items),
        limit=data["execution"]["call_limit"],
        reserved=usage["reserved"],
        mock_transport_sends=probe.sent.total(),
        responses=usage["responses"],
        successful=raw["success_items"],
        failed_or_unknown=raw["failed_items"] - states["SKIPPED"],
        unknown_results=states["UNKNOWN"],
        not_executed=states["SKIPPED"],
        mandatory=data["mandatory"],
        job_status=data["job_status"],
        review_status=data["review_status"],
        known_input=usage["known_input"],
        known_output=usage["known_output"],
        unknown_usage=usage["unknown"],
        supplier_requests=0,
        api_cost_cny=0,
        sends_by_clause={k.name: v for k, v in probe.sent.items()},
        errors={
            i["clause"]: i["machine"]["error_code"] for i in items if i["machine"]["error_code"]
        },
    )
    assert (
        stats["reserved"],
        stats["mock_transport_sends"],
        stats["successful"],
        stats["failed_or_unknown"],
        stats["not_executed"],
        stats["mandatory"],
        stats["unknown_usage"],
    ) == expected
    assert stats["judge_mode"] == "simulated"
    print("R06", json.dumps(stats, sort_keys=True))
    if folder := os.getenv("CP_R06_EVIDENCE"):
        with (Path(folder) / (name + ".json")).open("x") as f:
            json.dump(stats, f, indent=2)
    return data


def test_normal(db):
    app, path, jid = start(db)
    probe = Probe(db)
    assert probe.worker().once()
    data = measure("normal", app, path, probe, (6, 6, 6, 0, 0, 1, 0))
    assert data["usage"] == dict(
        reserved=6, responses=6, known_input=600, known_output=120, unknown=0
    )
    assert data["review_status"] == "PENDING_REVIEW"
    assert len({i["call"]["call_id"] for i in data["items"]}) == 6
    for i in data["items"]:
        c = i["call"]
        assert c["state"] == "RESPONSE" and c["reserved_at"] and c["latency_ms"] >= 0
        assert len(c["prompt_hash"]) == 64 and c["claim_version"] == 1
        assert (c["input_tokens"], c["output_tokens"]) == (100, 20)
    assert request(app, key="job", body=BODY).json()["job_id"] == str(jid)
    assert not probe.worker().once() and probe.sent.total() == 6
    assert "offline-placeholder" not in json.dumps(data) and "<contract>" not in json.dumps(data)


def test_server_replay_and_capability(db):
    app, path, jid = start(db)
    other = create_app(db, Profile())
    replay = request(other, key="job", body=BODY)
    assert replay.headers["Idempotency-Replayed"] == "true"
    assert replay.json()["execution"] == SIM.identity and replay.json()["job_id"] == str(jid)
    assert request(other, key="job", body=BODY | {"title": "new"}).status_code == 409
    assert request(other, "GET", "/health").json()["judge_mode"] == "mock"
    assert read(other, path, "")["judge_mode"] == "simulated"
    for profile in (Profile("simulated", 1), Profile("simulated", 6, "failure")):
        assert Probe(db, profile).worker().claim() is None
    mock = Worker(db, "mock", FakeJudge())
    assert mock.claim() is None
    _, second, _ = start(db, Profile(), key="other")
    assert mock.once()
    assert read(app, second)["judge_mode"] == "mock"
    assert read(app, path, "")["status"] == "QUEUED"
    assert Probe(db).worker().once()
    assert read(app, path)["execution"] == SIM.identity
    assert not mock.once()


@pytest.mark.parametrize(
    ("limit", "expected"), [(0, (0, 0, 0, 0, 6, 6, 0)), (2, (2, 2, 2, 0, 4, 5, 0))]
)
def test_limit(db, limit, expected):
    profile = Profile("simulated", limit)
    app, path, _ = start(db, profile)
    probe = Probe(db, profile)
    assert probe.worker().once()
    data = measure(f"limit{limit}", app, path, probe, expected)
    assert data["job_status"] == "BUDGET_INFEASIBLE" and data["effective_max_reviews"] == 2
    assert all(i["review_route"] is None for i in data["items"])
    assert sum(i["machine"]["error_code"] == "CALL_LIMIT" for i in data["items"]) == 6 - limit
    read(app, path, "/final-report", 409)


def test_http_limits(db):
    app, path, _ = start(db)
    probe = Probe(db, cases={LAW: "429", CAP: "500", UNCAP: "503"})
    assert probe.worker().once()
    data = measure("http", app, path, probe, (6, 6, 3, 3, 0, 3, 3))
    assert data["job_status"] == "BUDGET_INFEASIBLE"
    errors = {i["machine"]["error_code"] for i in data["items"]}
    assert errors == {None, "HTTP_429", "HTTP_500", "HTTP_503"}


def test_mixed_usage_and_evidence(db):
    app, path, _ = start(db, budget=5)
    probe = Probe(
        db,
        cases=dict(
            zip(
                ClauseKey,
                ["mixed", "invalid", "business", "missing", "protocol", "timeout"],
                strict=True,
            )
        ),
    )
    assert probe.worker().once()
    data = read(app, path)
    rows = {ClauseKey[i["clause"]]: i for i in data["items"]}
    assert data["mandatory"] == 5
    assert rows[LAW]["review_reason"] == "mixed_invalid"
    assert [s["valid"] for s in rows[LAW]["machine"]["spans"]] == [True, False]
    assert rows[CAP]["review_reason"] == "all_invalid"
    assert rows[UNCAP]["machine"]["error_code"] == "INVALID_BUSINESS"
    assert rows[UNCAP]["call"]["input_tokens"] == 100
    assert data["usage"] == dict(
        reserved=6, responses=4, known_input=300, known_output=60, unknown=3
    )
    for clause, i in rows.items():
        if probe.cases[clause] != "missing":
            assert i["can_correct"] and not i["can_confirm"] and i["review_route"] == "to_human"
        else:
            assert i["call"]["input_tokens"] is None and i["call"]["state"] == "RESPONSE"


def test_adjust_finish(db):
    profile = Profile("simulated", 6, "failure")
    app, path, _ = start(db, profile, budget=0)
    probe = Probe(db, profile)
    assert probe.worker().once()
    before = read(app, path)
    assert before["job_status"] == "BUDGET_INFEASIBLE" and before["shortfall"] == 1
    read(app, path, "/final-report", 409)
    reply(post(app, path, None, dict(max_reviews=1, expected_version=0)))
    reply(post(app, path, CAP, CORRECT | dict(expected_version=1), key="correct"))
    data = measure("adjusted", app, path, probe, (6, 6, 5, 1, 0, 1, 1))
    final = read(app, path, "/final-report")
    assert final["usage"] == before["usage"] == data["usage"]
    assert final["execution"] == profile.identity and final["review_status"] == "COMPLETED"
    assert final["corrected"] == 1 and final["auto"] == 5 and final["review_version"] == 2
    assert not probe.worker().once()


@pytest.mark.parametrize("same", [True, False])
def test_concurrent_reservations(db, same):
    profile = Profile("simulated", 1)
    app, path, jid = start(db, profile)
    probe = Probe(db, profile)
    w = probe.worker()
    token = w.claim()

    def attempt(i):
        try:
            return w.reserve(token, LAW if same or i == 0 else CAP)
        except LostClaim:
            return "lost"

    values = race(2, attempt)
    assert sum(isinstance(x, UUID) for x in values) == 1
    assert ("lost" if same else None) in values
    assert read(app, path, "")["usage"]["reserved"] == 1
    expire(db, jid)
    assert probe.worker("next").once()
    data = measure(
        "crash_before_send" if same else "last_slot", app, path, probe, (1, 0, 0, 1, 5, 6, 1)
    )
    assert data["job_status"] == "BUDGET_INFEASIBLE"
    assert sum(i["call"]["state"] == "UNKNOWN" for i in data["items"]) == 1


def test_blocked_takeover(db):
    app, path, jid = start(db)
    probe = Probe(db, block=True)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(probe.worker().once)
        try:
            assert probe.entered.wait(5)
            assert db.kw["bind"].pool.checkedout() == 0
            with db.begin() as s:
                job = s.get(Job, jid, with_for_update={"nowait": True})
                assert (
                    s.get(Item, (jid, LAW.name), with_for_update={"nowait": True}).call_state
                    == "RESERVED"
                )
                job.lease_until = sa.func.clock_timestamp() - sa.text("interval '1 second'")
            assert probe.worker().once()
            reply(post(app, path, LAW, CORRECT))
            before = read(app, path)
        finally:
            probe.release.set()
        assert not future.result(timeout=5)
    data = measure("blocked", app, path, probe, (6, 6, 5, 1, 0, 2, 1))
    assert data == before
    law = next(i for i in data["items"] if i["clause"] == LAW.name)
    assert law["machine"]["error_code"] == "RESULT_UNKNOWN"
    assert law["final_source"] == "HUMAN_CORRECTED" and law["call"]["state"] == "UNKNOWN"


@pytest.mark.parametrize("state", ["RESERVED", "RESPONSE"])
def test_db_abort(db, state):
    app, path, jid = start(db)
    probe = Probe(db)
    # Deferred trigger aborts the commit itself, after SQLAlchemy has flushed the row.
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
    with pytest.raises(sa.exc.DBAPIError):
        probe.worker().once()
    with db.begin() as s:
        s.execute(sa.text("DROP TRIGGER reject_call ON review_items"))
        item = s.get(Item, (jid, LAW.name))
        assert item.status == "PENDING" and item.judgment is None and item.error_code is None
        assert item.call_state == ("NONE" if state == "RESERVED" else "RESERVED")
    assert probe.sent.total() == int(state == "RESPONSE")
    expire(db, jid)
    assert probe.worker("other").once()
    if state == "RESPONSE":
        data = measure("save_rollback", app, path, probe, (6, 6, 5, 1, 0, 2, 1))
        assert any(i["call"]["state"] == "UNKNOWN" for i in data["items"])
    else:
        assert read(app, path, "")["success_items"] == 6 and probe.sent.total() == 6


def test_partial_and_fenced_result(db):
    app, path, jid = start(db)
    probe = Probe(db)
    worker = probe.worker()
    token = worker.claim()
    for clause in (LAW, CAP):
        uid = worker.reserve(token, clause)
        result = worker.judge.run(query_for(token, clause))
        with pytest.raises(LostClaim):
            worker.save_call(token, clause, uuid4(), result)
        with pytest.raises(LostClaim):
            worker.save_call(token, clause, uid, replace(result, prompt_hash="0" * 64))
        with pytest.raises(LostClaim):
            worker.save_call(
                token, clause, uid, replace(result, query_id=f"{jid}::ANTI_ASSIGNMENT")
            )
        if clause == LAW:
            worker.save_call(token, clause, uid, result)
    expire(db, jid)
    with pytest.raises(LostClaim):
        worker.save_call(token, CAP, uid, result)
    assert probe.worker("next").once()
    assert read(app, path, "")["success_items"] == 5
    assert probe.sent == Counter(ClauseKey)


def test_attempts_exhausted(db):
    app, path, jid = start(db)
    probe = Probe(db)
    w = probe.worker(attempts=1)
    w.reserve(w.claim(), LAW)
    expire(db, jid)
    assert w.claim() is None and w.claim() is None
    data = read(app, path)
    assert data["mandatory"] == 6 and data["job_status"] == "BUDGET_INFEASIBLE"
    assert data["usage"]["reserved"] == 1 and not probe.sent
    assert sum(i["machine"]["error_code"] == "ATTEMPTS_EXHAUSTED" for i in data["items"]) == 5


def test_upgrade_completed_and_queued_mock(db):
    app, path, jid = start(db, Profile(), 1)
    assert Worker(db, "legacy", FakeJudge()).once()
    reply(post(app, path, CAP, CORRECT))
    baseline = read(app, path, "/final-report")
    _, pending, _ = start(db, Profile(), key="queued")
    with db.kw["bind"].begin() as conn:
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "r04_human_review")
        assert "execution" not in {c["name"] for c in sa.inspect(conn).get_columns("review_jobs")}
        assert conn.exec_driver_sql("select count(*) from review_operations").scalar() == 1
        assert conn.exec_driver_sql("select count(*) from review_items").scalar() == 12
        command.upgrade(cfg, "r06_model_execution")
        assert (
            conn.exec_driver_sql("select version_num from alembic_version").scalar()
            == "r06_model_execution"
        )
        migrate(conn)
    new = create_app(db, SIM)
    assert read(new, path, "/final-report") == baseline
    assert read(new, pending, "")["judge_mode"] == "mock"
    assert request(new, key="queued", body=BODY).json()["execution"] == Profile().identity
    assert not Probe(db).worker().once()
    assert Worker(db, "compat", FakeJudge()).once()
    assert read(new, pending)["review_status"] == "PENDING_REVIEW"
    with pytest.raises(sa.exc.DBAPIError), db.begin() as s:
        s.get(Job, jid).execution = SIM.identity
    with pytest.raises(sa.exc.IntegrityError), db.begin() as s:
        s.get(Item, (jid, LAW.name)).input_tokens = -1
    print("r04 -> r06: unchanged final report, receipt and queued mock. Constraints enforced.")
