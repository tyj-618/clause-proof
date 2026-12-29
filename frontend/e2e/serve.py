"""Run from the repository root. Ctrl+C stops both children and removes only our schema."""

import json
import os
import signal
import sys
import time
from collections import Counter
from multiprocessing import get_context
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import sessionmaker

from clauseproof.service.api import create_app
from clauseproof.service.db import engine
from clauseproof.service.review import FakeJudge
from clauseproof.service.simulation import Profile, Simulation
from clauseproof.service.worker import Worker


def guard(c, schema):
    if c.exec_driver_sql("select current_database(),current_schema()").one() != (
        "clauseproof_test",
        schema,
    ):
        raise RuntimeError("Unexpected target")


def serve(schema):
    db = sessionmaker(engine(test=True, schema=schema))
    app = create_app(db)
    # Isolated launcher only. No model dispatch route on the application.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
    from test_controlled_pg import Meter, permit

    meter = Meter(db)
    seeded = meter.worker(permit("browser")).run()
    assert meter.sent == 6

    @app.get("/api/test-fixture")
    def fixture():
        return {"job_id": seeded["job_id"], "mock_sends": meter.sent}

    uvicorn.run(app, host="127.0.0.1", port=8015, access_log=False)


class CountedFakeJudge(FakeJudge):
    def __init__(self):
        super().__init__()
        self.calls = Counter()

    def judge(self, query):
        self.calls[query.contract_id] += 1
        return super().judge(query)


def work(schema):
    db = sessionmaker(engine(test=True, schema=schema))
    profile = Profile.configured()
    judge = CountedFakeJudge() if profile.mode == "mock" else Simulation.local(profile)
    worker = Worker(db, "e2e", judge)
    while True:
        if worker.once():
            if isinstance(judge, CountedFakeJudge) and (folder := os.getenv("CP_R05_EVIDENCE")):
                Path(folder, "judge-calls.json").write_text(json.dumps(judge.calls, indent=2))
        else:
            time.sleep(0.15)


def stop(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    schema = "cp_test_" + uuid4().hex
    admin = engine(test=True)
    if (admin.url.host, admin.url.port, admin.url.database) != (
        "127.0.0.1",
        55432,
        "clauseproof_test",
    ):
        sys.exit("Invalid database")
    with admin.begin() as c:
        guard(c, "public")
        c.execute(sa.schema.CreateSchema(schema))
    children = []
    pool = engine(test=True, schema=schema)
    try:
        with pool.begin() as c:
            guard(c, schema)
            cfg = Config("alembic.ini")
            cfg.attributes["connection"] = c
            command.upgrade(cfg, "head")
        print("test service", os.getpid(), schema, flush=True)
        signal.signal(signal.SIGTERM, stop)
        for target in (serve, work):
            proc = get_context("spawn").Process(target=target, args=(schema,))
            proc.start()
            children.append(proc)
        while all(p.is_alive() for p in children):
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        for p in children:
            if p.is_alive():
                p.terminate()
            p.join()
        try:
            if folder := os.getenv("CP_R05_EVIDENCE"):
                with pool.connect() as c:
                    guard(c, schema)
                    rows = c.exec_driver_sql("""
                    SELECT j.id, claim_version, attempt_count, review_version,
                      (SELECT count(*) FROM review_items i
                       WHERE i.job_id=j.id AND i.completed_at IS NOT NULL) AS processed,
                      (SELECT count(*) FROM review_operations o
                       WHERE o.job_id=j.id AND clause IS NOT NULL) AS decisions
                    FROM review_jobs j ORDER BY created_at""").mappings()
                    Path(folder, "db-checks.json").write_text(
                        json.dumps([dict(r) for r in rows], default=str, indent=2)
                    )
        finally:
            pool.dispose()
            with admin.begin() as c:
                guard(c, "public")
                c.execute(sa.schema.DropSchema(schema, cascade=True))
            admin.dispose()
            print("removed", schema, flush=True)
