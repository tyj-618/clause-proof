"""One explicitly bound synthetic job. Production sending is sealed for R07."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import sessionmaker

from clauseproof.models import ClauseKey
from clauseproof.service import bigmodel as glm
from clauseproof.service.db import Item, Job, engine
from clauseproof.service.review import assign, audit, cost_audit
from clauseproof.service.simulation import digest
from clauseproof.service.worker import (
    Claim,
    LostClaim,
    complete,
    finish,
    items,
    locked,
    mark_reserved,
    now,
    query_for,
    record_result,
)

LEASE = timedelta(seconds=glm.DEADLINE + 30)


def current_tree():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=glm.ROOT, text=True).strip()

    if git("status", "--porcelain", "--untracked-files=no"):
        raise PermissionError("unapproved changes")
    return git("rev-parse", "HEAD^{tree}")


def identity(run_id, expires, tree, source, budget_micro=glm.BUDGET, call_limit=6):
    report = glm.preflight()
    spec = report["binding"]
    return dict(
        judge_mode="live",
        run_id=run_id,
        expires=expires,
        tree=tree,
        source=source,
        model=spec["model"],
        protocol=spec["protocol"],
        contract_sha256=spec["contract_sha256"],
        version=report["config_digest"],
        prompt_version=digest(spec["requests"]),
        prompts={c: r["prompt_hash"] for c, r in spec["requests"].items()},
        call_limit=call_limit,
        budget_micro=budget_micro,
    )


def validate(auth, offline):
    if not isinstance(auth, dict) or not re.fullmatch(
        "[a-z0-9][a-z0-9_-]{0,63}", str(auth.get("run_id", ""))
    ):
        raise PermissionError("invalid approval")
    limit = auth.get("call_limit")
    budget = auth.get("budget_micro")
    expires = auth.get("expires")
    if (
        not isinstance(auth["run_id"], str)
        or type(limit) is not int
        or not 0 <= limit <= 6
        or type(budget) is not int
        or not 0 <= budget <= glm.BUDGET
        or type(expires) is not int
        or expires <= time.time()
    ):
        raise PermissionError("invalid or expired approval")
    expected = identity(
        auth["run_id"],
        expires,
        "0" * 40 if offline else current_tree(),
        "offline_test" if offline else "provider",
        budget,
        limit,
    )
    if digest(expected) != digest(auth):
        raise PermissionError("identity mismatch")
    if not offline:
        glm.billing_gate()


def close(session, job, batch, reason):
    for item in batch:
        if item.status == "PENDING":
            outstanding = item.call_state == "RESERVED"
            item.call_state = "UNKNOWN" if outstanding else "SKIPPED"
            complete(item, None, "RESULT_UNKNOWN" if outstanding else reason)
    job.stop_reason = reason
    session.flush()  # materialize completion timestamps for R02
    assign(job, batch)
    finish(job)


def lookup(session, run_id):
    return session.scalar(
        sa.select(Job)
        .where(
            Job.execution["judge_mode"].astext == "live", Job.execution["run_id"].astext == run_id
        )
        .with_for_update()
    )


def retire_expired(session, job):
    if job.status == "RUNNING" and job.lease_until <= session.scalar(sa.select(now())):
        job.claim_version += 1
        close(session, job, items(session, job), "LEASE_EXPIRED")
        return True
    return False


def recover(db, run_id):
    """Cleanup only, even if authorization has expired. Never claims new work."""
    with db.begin() as s:
        job = lookup(s, run_id)
        return bool(job and retire_expired(s, job))


def reap_expired(db):
    """Housekeeping only. No claim, authorized transport, or retry path."""
    with db.begin() as session:
        job = session.scalar(
            sa.select(Job)
            .where(
                Job.execution["judge_mode"].astext == "live",
                Job.status == "RUNNING",
                Job.lease_until <= now(),
            )
            .order_by(Job.lease_until)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        return bool(job and retire_expired(session, job))


def status(db, run_id):
    with db.begin() as s:
        job = lookup(s, run_id)
        if not job:
            raise ValueError("unknown run")
        batch = items(s, job)
        return dict(
            job_id=str(job.id),
            status=job.status,
            execution=job.execution,
            stop_reason=job.stop_reason,
            usage=audit(batch),
            cost=cost_audit(job, batch),
        )


class Controlled:
    def __init__(self, db, auth, transport=None):
        if transport is not None and type(transport) is not httpx.MockTransport:
            raise PermissionError("only in-memory test injection allowed")
        self.db = db
        self.transport = transport
        self.auth = json.loads(json.dumps(auth))
        self.owner = str(uuid4())
        self.check()

    def check(self):
        validate(self.auth, self.transport is not None)

    def claim(self):
        self.check()
        key = "r07:" + self.auth["run_id"]
        text = glm.CONTRACT.read_bytes().decode()
        if hashlib.sha256(text.encode()).hexdigest() != self.auth["contract_sha256"]:
            raise PermissionError("contract drift")
        with self.db.begin() as s:
            if self.transport is not None:
                database, schema = s.execute(
                    sa.text("SELECT current_database(),current_schema()")
                ).one()
                if database != "clauseproof_test" or not re.fullmatch(
                    "cp_test_[a-f0-9]{32}", schema or ""
                ):
                    raise PermissionError("isolated fixture only")
            stmt = (
                insert(Job)
                .values(
                    idempotency_key=key,
                    request_hash=digest(self.auth),
                    execution=self.auth,
                    contract_text=text,
                    title="Lantern trial · " + self.auth["run_id"],
                    max_reviews=0,
                    status="RUNNING",
                    lease_owner=self.owner,
                    lease_until=now() + LEASE,
                    claim_version=1,
                    attempt_count=1,
                )
                .on_conflict_do_nothing()
                .returning(Job)
            )
            job = s.scalar(stmt)
            if job is None:
                job = lookup(s, self.auth["run_id"])
                if (
                    not job
                    or job.execution != self.auth
                    or job.contract_text != text
                    or job.request_hash != digest(self.auth)
                ):
                    raise PermissionError("run already bound")
                retire_expired(s, job)
                return None
            s.add_all(Item(job_id=job.id, clause=c.name) for c in ClauseKey)
            return Claim(job.id, self.owner, job.claim_version, text, tuple(ClauseKey))

    def owned(self, s, token):
        job = locked(s, token)
        if (
            token.owner != self.owner
            or job.execution != self.auth
            or token.text != job.contract_text
            or job.stop_reason
        ):
            raise LostClaim
        return job

    def reserve(self, token, clause):
        self.check()
        spec = glm.preflight()["binding"]["requests"][clause.name]
        query = query_for(token, clause)
        fingerprint = glm.prompt_digest(query)
        if fingerprint != self.auth["prompts"][clause.name] or fingerprint != spec["prompt_hash"]:
            raise PermissionError("prompt drift")
        with self.db.begin() as s:
            job = self.owned(s, token)
            batch = items(s, job)
            row = next(i for i in batch if i.clause == clause.name)
            usage = audit(batch)
            if row.call_state != "NONE" or row.status != "PENDING" or usage["unknown"]:
                raise LostClaim
            reason = None
            if usage["reserved"] >= job.execution["call_limit"]:
                reason = "CALL_LIMIT"
            elif cost_audit(job, batch)["remaining_micro"] < spec["reserve_micro"]:
                reason = "BUDGET_LIMIT"
            if reason:
                close(s, job, batch, reason)
                return None
            job.updated_at = now()
            job.lease_until = now() + LEASE
            row.reserve_micro = spec["reserve_micro"]
            return mark_reserved(row, token, fingerprint)

    def _send_item(self, session, token, clause, call_id, *, marked):
        job = self.owned(session, token)
        item = session.get(Item, (job.id, clause.name))
        if (
            not item
            or item.status != "PENDING"
            or item.call_state != "RESERVED"
            or item.call_id != call_id
            or item.call_version != token.version
            or (item.dispatched_at is not None) != marked
            or item.prompt_hash != self.auth["prompts"][clause.name]
            or item.prompt_hash != glm.prompt_digest(query_for(token, clause))
            or job.request_hash != digest(self.auth)
            or job.lease_until <= session.scalar(sa.select(now())) + timedelta(seconds=glm.DEADLINE)
        ):
            raise LostClaim
        return item

    def _before_send(self, token, clause, call_id):
        self.check()
        # A fresh session sees any takeover committed during the dispatch marker commit.
        # Closing this read transaction releases the job lock before transport I/O.
        with self.db() as session:
            session.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            session.execute(sa.text("SET LOCAL statement_timeout = '3s'"))
            self._send_item(session, token, clause, call_id, marked=True)
        if time.time() >= self.auth["expires"]:
            raise PermissionError("expired")

    def dispatch(self, token, clause, call_id):
        query = query_for(token, clause)
        self.check()
        with self.db.begin() as s:
            item = self._send_item(s, token, clause, call_id, marked=False)
            item.dispatched_at = now()
        if time.time() >= self.auth["expires"]:
            raise PermissionError("expired")
        transport = self.transport
        if transport is None:
            glm.billing_gate()
            key = os.environ.get("CP_R07_BIGMODEL_KEY")
            if not key or not key.isascii() or not key.isprintable() or key.strip() != key:
                raise PermissionError("invalid dedicated credential")
            transport = httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
        else:
            key = "offline-sentinel"
        req = glm.request(query, key)
        return asyncio.run(
            glm.exchange(
                query, req, transport, before_send=lambda: self._before_send(token, clause, call_id)
            )
        )

    def save(self, token, clause, call_id, result):
        with self.db.begin() as s:
            job = self.owned(s, token)
            batch = items(s, job)
            row = next(i for i in batch if i.clause == clause.name)
            if row.dispatched_at is None:
                raise LostClaim
            record_result(job, row, token, call_id, result)
            row.cached_tokens = result.cached_tokens
            row.estimated_micro = result.cost
            job.updated_at = now()
            stop = result.error if result.error != "INVALID_BUSINESS" else None
            if result.cost is None:
                stop = stop or "UNKNOWN_USAGE"
            elif result.cost > row.reserve_micro:
                stop = stop or "ESTIMATE_EXCEEDED"
            if stop or all(i.status != "PENDING" for i in batch):
                close(s, job, batch, stop)
                return False
            return True

    def execute(self, token):
        try:
            for clause in token.pending:
                cid = self.reserve(token, clause)
                if cid is None:
                    return
                result = self.dispatch(token, clause, cid)
                if not self.save(token, clause, cid, result):
                    return
        except LostClaim:
            return
        except (OSError, sa.exc.SQLAlchemyError, subprocess.CalledProcessError) as error:
            reason = (
                "DATABASE_ERROR" if isinstance(error, sa.exc.SQLAlchemyError) else "AUTH_INVALID"
            )
            try:
                with self.db.begin() as s:
                    job = self.owned(s, token)
                    close(s, job, items(s, job), reason)
            except LostClaim:
                return

    def run(self):
        token = self.claim()
        if token:
            self.execute(token)
        return status(self.db, self.auth["run_id"])


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("preflight")
    for cmd in ("status", "recover"):
        sub = commands.add_parser(cmd)
        sub.add_argument("run_id")
        sub.add_argument("--test-schema", required=True)
    commands.add_parser("execute").add_argument("approval", type=Path)
    args = parser.parse_args()
    if args.command == "preflight":
        result = glm.preflight()
    elif args.command == "execute":
        try:
            path = args.approval.resolve(strict=True)
            if path.is_relative_to(glm.ROOT) or not path.is_file():
                raise PermissionError
            auth = json.loads(path.read_bytes(), object_pairs_hook=glm.unique)
            validate(auth, False)
        except (OSError, ValueError, RecursionError):
            raise SystemExit(
                "Execution denied: no verified billing bound or valid approval"
            ) from None
        result = Controlled(sessionmaker(engine()), auth).run()
    else:
        db = sessionmaker(engine(test=True, schema=args.test_schema))
        if args.command == "recover":
            recover(db, args.run_id)
        result = status(db, args.run_id)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
