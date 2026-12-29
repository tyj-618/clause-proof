"""Short PostgreSQL transactions, with a fenced claim per job."""

import argparse
import time
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from clauseproof.judge import prompt_digest
from clauseproof.models import ClauseKey, Query
from clauseproof.service.db import Item, Job, Sessions, engine
from clauseproof.service.review import FakeJudge, assign, evaluate
from clauseproof.service.simulation import Profile, Result, Simulation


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


def complete(item: Item, data: dict | None, error: str | None) -> None:
    item.status = "SUCCEEDED" if data is not None else "FAILED"
    item.judgment = data
    item.error_code = error
    item.completed_at = now()


def query_for(token: Claim, clause: ClauseKey) -> Query:
    return Query(f"{token.job_id}::{clause.name}", str(token.job_id), clause, token.text)


def mark_reserved(item: Item, token: Claim, fingerprint: str) -> UUID:
    item.call_state = "RESERVED"
    item.call_id = uuid4()
    item.call_version = token.version
    item.prompt_hash = fingerprint
    item.reserved_at = now()
    return item.call_id


def record_result(job: Job, item: Item, token: Claim, call_id: UUID, result: Result) -> None:
    if (
        not item
        or item.status != "PENDING"
        or item.call_state != "RESERVED"
        or item.call_id != call_id
        or item.call_version != token.version
        or result.query_id != f"{job.id}::{item.clause}"
        or result.prompt_hash != item.prompt_hash
    ):
        raise LostClaim
    item.call_state = (
        "RESPONSE"
        if result.input_tokens is not None or result.error in (None, "INVALID_BUSINESS")
        else "ERROR"
    )
    item.latency_ms = result.latency_ms
    item.input_tokens = result.input_tokens
    item.output_tokens = result.output_tokens
    complete(item, result.data, result.error)


class Worker:
    def __init__(
        self,
        db: Sessions,
        owner: str,
        judge: FakeJudge | Simulation,
        lease: int = 30,
        attempts: int = 3,
    ):
        if not owner.strip() or lease < 1 or attempts < 1:
            raise ValueError("invalid worker configuration")
        if not isinstance(judge, (FakeJudge, Simulation)):
            raise ValueError("Offline judges only")
        self.profile = judge.profile if isinstance(judge, Simulation) else Profile()
        self.db, self.owner, self.judge = db, owner, judge
        self.duration = timedelta(seconds=lease)
        self.attempts = attempts

    def owned(self, session: Session, token: Claim) -> Job:
        job = locked(session, token)
        if (
            token.owner != self.owner
            or job.execution != self.profile.identity
            or job.contract_text != token.text
        ):
            raise LostClaim
        return job

    def claim(self) -> Claim | None:
        with self.db.begin() as session:
            stmt = (
                sa.select(Job)
                .where(
                    Job.execution == self.profile.identity,
                    sa.or_(
                        Job.status == "QUEUED",
                        sa.and_(Job.status == "RUNNING", Job.lease_until <= now()),
                    ),
                )
                .order_by(Job.created_at, Job.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            job = session.scalar(stmt)
            if not job:
                return None
            batch = items(session, job)
            exhausted = job.attempt_count >= self.attempts
            job.status = "RUNNING"
            job.lease_owner = self.owner
            job.lease_until = now() + self.duration
            job.updated_at = now()
            job.claim_version += 1
            if not exhausted:
                job.attempt_count += 1
            # Only a new fenced claim may retire an outstanding reservation.
            for item in batch:
                if item.call_state == "RESERVED":
                    item.call_state = "UNKNOWN"
                    complete(item, None, "RESULT_UNKNOWN")
                elif exhausted and self.profile.mode == "simulated" and item.status == "PENDING":
                    item.call_state = "SKIPPED"
                    complete(item, None, "ATTEMPTS_EXHAUSTED")
            pending = {i.clause for i in batch if i.status == "PENDING"}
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
            job = self.owned(session, token)
            job.lease_until = now() + self.duration
            job.updated_at = now()

    def save(self, token: Claim, clause: ClauseKey, data: dict | None) -> None:
        with self.db.begin() as session:
            job = self.owned(session, token)
            item = session.get(Item, (job.id, clause.name))
            if item.status != "PENDING":
                raise LostClaim
            if self.profile.mode != "mock":
                raise LostClaim
            complete(item, data, None if data is not None else "MODEL_FAILURE")
            job.updated_at = now()

    def reserve(self, token: Claim, clause: ClauseKey) -> UUID | None:
        """The job lock serializes quota decisions across all six item keys."""
        if self.profile.mode != "simulated" or clause not in token.pending:
            raise LostClaim
        fingerprint = prompt_digest(query_for(token, clause))
        with self.db.begin() as session:
            job = self.owned(session, token)
            batch = items(session, job)
            item = next(i for i in batch if i.clause == clause.name)
            if item.status != "PENDING" or item.call_state != "NONE":
                raise LostClaim
            job.updated_at = now()
            job.lease_until = now() + self.duration
            if sum(i.call_id is not None for i in batch) >= job.execution["call_limit"]:
                item.call_state = "SKIPPED"
                complete(item, None, "CALL_LIMIT")
                return None
            return mark_reserved(item, token, fingerprint)

    def save_call(self, token: Claim, clause: ClauseKey, call_id: UUID, result: Result) -> None:
        with self.db.begin() as session:
            job = self.owned(session, token)
            item = session.get(Item, (job.id, clause.name))
            record_result(job, item, token, call_id, result)
            job.updated_at = now()

    def finalize(self, token: Claim) -> None:
        with self.db.begin() as session:
            job = self.owned(session, token)
            assign(job, items(session, job))
            finish(job)

    def fail(self, token: Claim) -> None:
        with self.db.begin() as session:
            finish(self.owned(session, token), "EXECUTION_ERROR")

    def execute(self, token: Claim) -> None:
        for clause in token.pending:
            query = query_for(token, clause)
            if isinstance(self.judge, Simulation):
                call_id = self.reserve(token, clause)
                if call_id:
                    # No session or DB transaction spans the transport.
                    result = self.judge.run(query)
                    self.save_call(token, clause, call_id, result)
                continue
            self.renew(token)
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
    profile = Profile.configured()
    judge = FakeJudge() if profile.mode == "mock" else Simulation.local(profile)
    worker = Worker(sessionmaker(engine()), args.owner, judge, args.lease, args.attempts)
    # Separate cleanup path: never dispatch or claim a controlled job in Worker.
    from clauseproof.service.controlled import reap_expired

    next_sweep = 0
    while True:
        try:
            if not args.once and time.monotonic() >= next_sweep:
                reap_expired(worker.db)
                next_sweep = time.monotonic() + 10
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
