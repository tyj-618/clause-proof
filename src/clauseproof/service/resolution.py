"""Job-scoped human writes and consistent review/report snapshots."""

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clauseproof.locate import locate
from clauseproof.models import ClauseKey, Route
from clauseproof.service.db import Item, Job, Operation, Sessions
from clauseproof.service.review import allocation, assign, audit, call_details, cost_audit


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def checked_text(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise ValueError("empty or invalid text")
    value.encode("utf8")
    return value


class Citation(Input):
    start: StrictInt = Field(ge=0)
    end: StrictInt = Field(gt=0)
    quote: str = Field(max_length=4000)

    @field_validator("quote")
    @classmethod
    def nonblank(cls, value: str) -> str:
        return checked_text(value)


class Versioned(Input):
    expected_version: StrictInt = Field(ge=0)


class Adjustment(Versioned):
    max_reviews: StrictInt = Field(ge=0, le=6)


class Confirm(Versioned):
    action: Literal["CONFIRM"]


class Correct(Versioned):
    action: Literal["CORRECT"]
    present: Literal["PRESENT", "ABSENT"]
    note: str = Field(max_length=2000)
    evidence: list[Citation] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def validate_decision(self):
        checked_text(self.note)
        if bool(self.evidence) != (self.present == "PRESENT"):
            raise ValueError("invalid evidence count")
        if len({(x.start, x.end) for x in self.evidence}) != len(self.evidence):
            raise ValueError("duplicate interval")
        return self

    def verify(self, text: str) -> None:
        for x in self.evidence:
            if not x.start < x.end <= len(text) or text[x.start : x.end] != x.quote:
                raise HTTPException(422, "invalid_evidence_interval")


Decision = Annotated[Confirm | Correct, Field(discriminator="action")]


def receipt(op: Operation) -> dict:
    # Only immutable fields. Later decisions cannot change a replay.
    return dict(
        job_id=op.job_id,
        review_version=op.version,
        created_at=op.created_at,
        action=op.action,
        clause=op.clause,
        final_present=op.final_present,
        evidence=op.evidence,
        note=op.note,
        old_budget=op.old_budget,
        new_budget=op.new_budget,
    )


def parent(session: Session, jid: UUID, *, write: bool) -> Job:
    job = session.get(Job, jid, with_for_update={"read": not write})
    if job is None:
        raise HTTPException(404, "unknown_job")
    return job


def machine(item: Item, text: str) -> dict:
    data = item.judgment or {}
    spans = []
    for s in data.get("spans", []):
        actual = text[s["start"] : s["end"]] if s["valid"] else None
        spans.append({**s, "original_text": actual})
    return dict(
        status=item.status,
        error_code=item.error_code,
        present=data.get("present"),
        confidence=data.get("confidence"),
        spans=spans,
        initial_route=data.get("initial_route"),
        initial_reason=data.get("initial_reason"),
    )


def confirmable(item: Item) -> bool:
    # Recomputed CP-R02 assignment guarantees complete evidence for a CONFIDENCE slot.
    return (
        item.status == "SUCCEEDED"
        and item.review_reason == "CONFIDENCE"
        and item.judgment["present"] in ("present", "absent")
    )


@dataclass
class Snapshot:
    job: Job
    items: list[Item]
    decisions: dict[str, Operation]
    status: str

    @classmethod
    def load(cls, session: Session, job: Job):
        items = list(
            session.scalars(select(Item).where(Item.job_id == job.id).order_by(Item.clause))
        )
        if job.status in ("QUEUED", "RUNNING", "FAILED"):
            return cls(job, items, {}, "UNAVAILABLE" if job.status == "FAILED" else "NOT_READY")
        ops = list(
            session.scalars(
                select(Operation).where(Operation.job_id == job.id).order_by(Operation.version)
            )
        )
        decisions = {o.clause: o for o in ops if o.clause is not None}
        try:
            check_plan(job, items, ops, decisions)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            raise HTTPException(409, "inconsistent_review_data") from None
        if job.status == "BUDGET_INFEASIBLE":
            status = "BUDGET_REQUIRED"
        else:
            status = (
                "COMPLETED" if len(decisions) == job.effective_max_reviews else "PENDING_REVIEW"
            )
        return cls(job, items, decisions, status)

    def describe(self, final: bool) -> dict:
        if final and self.status != "COMPLETED":
            raise HTTPException(409, "report_not_ready")
        job = self.job
        summary = job.result_summary or {}
        required = summary.get("human")
        result = dict(
            job_id=job.id,
            title=job.title,
            judge_mode=job.execution["judge_mode"],
            execution=job.execution,
            usage=audit(self.items),
            job_status=job.status,
            review_status=self.status,
            review_version=job.review_version,
            max_reviews=job.max_reviews,
            effective_max_reviews=job.effective_max_reviews,
            total_items=len(self.items),
            mandatory=summary.get("mandatory"),
            extra=summary.get("extra"),
            shortfall=summary.get("shortfall"),
            required_reviews=required,
            completed_reviews=len(self.decisions),
            pending_reviews=None if required is None else required - len(self.decisions),
            items=[],
        )
        if job.execution["judge_mode"] == "live":
            result.update(cost=cost_audit(job, self.items), stop_reason=job.stop_reason)
        if final:
            confirms = sum(d.action == "CONFIRM" for d in self.decisions.values())
            result.update(
                auto=summary["auto"],
                human=required,
                confirmed=confirms,
                corrected=len(self.decisions) - confirms,
            )
        else:
            result.update(
                contract_text=job.contract_text, can_adjust_budget=self.status == "BUDGET_REQUIRED"
            )
        for item in self.items:
            op = self.decisions.get(item.clause)
            auto = item.review_route == Route.AUTO_PASS.value
            initial = machine(item, job.contract_text)
            source = None
            if op:
                source = "HUMAN_CONFIRMED" if op.action == "CONFIRM" else "HUMAN_CORRECTED"
            elif auto:
                source = "AUTO"
            row = dict(
                clause=item.clause,
                machine=initial,
                call=call_details(item),
                review_route=item.review_route,
                review_reason=item.review_reason,
                decision=receipt(op) if op else None,
                final_source=source,
            )
            if final:
                row.update(
                    final_present=op.final_present if op else initial["present"].upper(),
                    final_evidence=op.evidence if op else initial["spans"],
                )
            else:
                pending = self.status == "PENDING_REVIEW" and not auto and not op
                state = (
                    "RESOLVED" if op else "AUTO" if auto else "PENDING" if pending else self.status
                )
                row.update(
                    review_status=state,
                    can_confirm=pending and confirmable(item),
                    can_correct=pending,
                )
            result["items"].append(row)
        return result


def check_plan(
    job: Job, items: list[Item], ops: list[Operation], decisions: dict[str, Operation]
) -> None:
    """Fail closed before presenting a completed report or accepting a new operation."""
    if [op.version for op in ops] != list(range(1, job.review_version + 1)):
        raise ValueError
    adjustments = [op for op in ops if op.action == "ADJUST"]
    if [(op.old_budget, op.new_budget) for op in adjustments] != (
        [] if job.adjusted_budget is None else [(job.max_reviews, job.adjusted_budget)]
    ):
        raise ValueError
    for item in items:
        if not item.completed_at or (item.status == "SUCCEEDED") != bool(item.judgment):
            raise ValueError
        if item.status == "FAILED" and (not item.error_code or item.judgment is not None):
            raise ValueError
        if item.judgment:
            spans = item.judgment["spans"]
            quotes = [s["quote"] for s in spans]
            if spans != [asdict(s) for s in locate(quotes, job.contract_text)]:
                raise ValueError
    summary, routes = allocation(job, items)
    expected = "BUDGET_INFEASIBLE" if summary["shortfall"] else "PLANNED"
    if job.adjusted_budget is not None and summary["mandatory"] <= job.max_reviews:
        raise ValueError
    if job.status != expected or summary != job.result_summary:
        raise ValueError
    for item in items:
        if routes[item.clause] != (item.review_route, item.review_reason):
            raise ValueError
        if item.clause in decisions:
            op = decisions[item.clause]
            if item.review_route != Route.TO_HUMAN.value:
                raise ValueError
            if op.action == "CONFIRM":
                if (
                    not confirmable(item)
                    or op.final_present != item.judgment["present"].upper()
                    or op.evidence != machine(item, job.contract_text)["spans"]
                ):
                    raise ValueError
            else:
                decision = Correct(
                    action="CORRECT",
                    expected_version=op.version - 1,
                    present=op.final_present,
                    note=op.note,
                    evidence=op.evidence,
                )
                try:
                    decision.verify(job.contract_text)
                except HTTPException as exc:
                    raise ValueError from exc


def view(db: Sessions, jid: UUID, *, final: bool) -> dict:
    # All writers lock the parent first. FOR SHARE keeps the three reads at one version.
    with db.begin() as session:
        return Snapshot.load(session, parent(session, jid, write=False)).describe(final)


def resolve(snapshot: Snapshot, op: Operation, body: Decision) -> None:
    if snapshot.status != "PENDING_REVIEW":
        raise HTTPException(409, "review_not_pending")
    item = next(i for i in snapshot.items if i.clause == op.clause)
    if item.review_route != Route.TO_HUMAN.value:
        raise HTTPException(409, "not_assigned")
    if item.clause in snapshot.decisions:
        raise HTTPException(409, "already_resolved")
    if isinstance(body, Confirm):
        if not confirmable(item):
            raise HTTPException(409, "correction_required")
        op.final_present = item.judgment["present"].upper()
        op.evidence = machine(item, snapshot.job.contract_text)["spans"]
    else:
        body.verify(snapshot.job.contract_text)
        op.final_present = body.present
        op.evidence = [x.model_dump() for x in body.evidence]
        op.note = body.note


def write(
    db: Sessions,
    jid: UUID,
    key: str,
    body: Adjustment | Confirm | Correct,
    clause: str | None = None,
) -> tuple[dict, bool]:
    if not key.strip() or "\x00" in key:
        raise HTTPException(422, "invalid_key")
    if clause is not None and clause not in ClauseKey.__members__:
        raise HTTPException(422, "invalid_clause")
    action = "ADJUST" if isinstance(body, Adjustment) else body.action
    raw = json.dumps([action, clause, body.model_dump()], sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    with db.begin() as session:
        job = parent(session, jid, write=True)
        previous = session.get(Operation, (jid, key))
        if previous:
            if previous.request_hash != digest:
                raise HTTPException(409, "idempotency_conflict")
            return receipt(previous), True
        if body.expected_version != job.review_version:
            raise HTTPException(409, "stale_version")
        snapshot = Snapshot.load(session, job)
        op = Operation(
            job_id=jid,
            idempotency_key=key,
            request_hash=digest,
            action=action,
            clause=clause,
            version=job.review_version + 1,
            evidence=[],
        )
        if isinstance(body, Adjustment):
            if snapshot.status != "BUDGET_REQUIRED" or job.adjusted_budget is not None:
                raise HTTPException(409, "budget_locked")
            if (
                body.max_reviews <= job.effective_max_reviews
                or body.max_reviews < job.result_summary["mandatory"]
            ):
                raise HTTPException(422, "insufficient_budget")
            op.old_budget, op.new_budget = job.max_reviews, body.max_reviews
            job.adjusted_budget = body.max_reviews
            assign(job, snapshot.items)
        else:
            resolve(snapshot, op, body)
        job.review_version = op.version
        job.updated_at = func.clock_timestamp()
        session.add(op)
        session.flush()
        return receipt(op), False
