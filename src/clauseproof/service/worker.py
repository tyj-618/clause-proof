"""Short PostgreSQL transactions, with a fenced claim per job."""

import argparse
import time
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from clauseproof.judge import Judge
from clauseproof.models import ClauseKey, Query
from clauseproof.service.db import Item, Job, Sessions, engine
from clauseproof.service.review import FakeJudge, assign, evaluate


class LostClaim(Exception):
    """Expired or superseded. Never translate this into a job failure."""


@dataclass(frozen=True)
class Claim:
    job_id: UUID
    owner: str
    version: int
    text: str
    pending: tuple[ClauseKey, ...]


def now():
    return sa.func.clock_timestamp()


def locked(session: Session, token: Claim) -> Job:
    # Acquire first, then check the database clock even if the lock had to wait.
    job = session.get(Job, token.job_id, with_for_update=True)
    if (
        not job
        or job.status != "RUNNING"
        or job.lease_owner != token.owner
        or job.claim_version != token.version
        or job.lease_until <= session.scalar(sa.select(now()))
    ):
        raise LostClaim
    return job


def items(session: Session, job: Job) -> list[Item]:
    return list(session.scalars(sa.select(Item).where(Item.job_id == job.id).order_by(Item.clause)))


def finish(job: Job, error: str | None = None) -> None:
    if error:
        job.status = "FAILED"
        job.error_code = error
    job.lease_until = job.lease_owner = None
    job.updated_at = job.finished_at = now()


class Worker:
    def __init__(self, db: Sessions, owner: str, judge: Judge, lease: int = 30, attempts: int = 3):
        if not owner.strip() or lease < 1 or attempts < 1:
            raise ValueError("invalid worker configuration")
        self.db, self.owner, self.judge = db, owner, judge
        self.duration = timedelta(seconds=lease)
        self.attempts = attempts

    def claim(self) -> Claim | None:
        with self.db.begin() as session:
            stmt = (
                sa.select(Job)
                .where(
                    sa.or_(
                        Job.status == "QUEUED",
                        sa.and_(Job.status == "RUNNING", Job.lease_until <= now()),
                    )
                )
                .order_by(Job.created_at, Job.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            job = session.scalar(stmt)
            if not job:
                return None
            batch = items(session, job)
            pending = {i.clause for i in batch if i.status == "PENDING"}
            exhausted = job.attempt_count >= self.attempts
            job.status = "RUNNING"
            job.lease_owner = self.owner
            job.lease_until = now() + self.duration
            job.updated_at = now()
            job.claim_version += 1
            if not exhausted:
                job.attempt_count += 1
            token = Claim(
                job.id,
                self.owner,
                job.claim_version,
                job.contract_text,
                tuple(c for c in ClauseKey if c.name in pending),
            )

            if not exhausted:
                return token
            # Fence a cleanup-only takeover in this same transaction. No new model attempt.
            session.flush()
            job = locked(session, token)
            if pending:
                finish(job, "ATTEMPTS_EXHAUSTED")
            else:
                assign(job, batch)
                finish(job)
            return None

    def renew(self, token: Claim) -> None:
        with self.db.begin() as session:
            job = locked(session, token)
            job.lease_until = now() + self.duration
            job.updated_at = now()

    def save(self, token: Claim, clause: ClauseKey, data: dict | None) -> None:
        with self.db.begin() as session:
            job = locked(session, token)
            item = session.get(Item, (job.id, clause.name))
            if item.status != "PENDING":
                raise LostClaim
            item.status = "SUCCEEDED" if data is not None else "FAILED"
            item.judgment = data
            item.error_code = None if data is not None else "MODEL_FAILURE"
            item.completed_at = now()
            job.updated_at = now()

    def finalize(self, token: Claim) -> None:
        with self.db.begin() as session:
            job = locked(session, token)
            assign(job, items(session, job))
            finish(job)

    def fail(self, token: Claim) -> None:
        with self.db.begin() as session:
            finish(locked(session, token), "EXECUTION_ERROR")

    def execute(self, token: Claim) -> None:
        for clause in token.pending:
            self.renew(token)
            query = Query(f"{token.job_id}::{clause.name}", str(token.job_id), clause, token.text)
            try:
                data = evaluate(self.judge, query)
            except Exception:
                self.fail(token)
                return
            self.save(token, clause, data)
        self.finalize(token)

    def once(self) -> bool:
        token = self.claim()
        if not token:
            return False
        try:
            self.execute(token)
        except LostClaim:
            return False
        return True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--owner", default=str(uuid4()))
    parser.add_argument("--lease", type=int, default=30)
    parser.add_argument("--attempts", type=int, default=3)
    args = parser.parse_args()
    worker = Worker(sessionmaker(engine()), args.owner, FakeJudge(), args.lease, args.attempts)
    while True:
        try:
            worked = worker.once()
        except sa.exc.SQLAlchemyError:
            if args.once:
                raise SystemExit("Database operation failed") from None
            print("Database operation failed; retrying", flush=True)
            worked = False
        if args.once:
            return
        if not worked:
            time.sleep(1)


if __name__ == "__main__":
    main()
