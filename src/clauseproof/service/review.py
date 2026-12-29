"""Offline mock and ephemeral adapter for CP-R02. No run files or evaluation labels."""

from collections.abc import Mapping
from dataclasses import asdict

from clauseproof import budget, route
from clauseproof.judge import CallMeta, Judge
from clauseproof.locate import locate
from clauseproof.models import ClauseKey, Judgment, Presence, Query, Record, Route, Span, Status
from clauseproof.service.db import Item, Job

SAMPLE = "This agreement is governed by the laws of California."


class ModelFailure(Exception):
    """Expected per-clause failure."""


class FakeJudge:
    """One synthetic example and explicit in-process test overrides only."""

    def __init__(self, script: Mapping[ClauseKey, Judgment | None] | None = None):
        self.script = script or {}

    def judge(self, query: Query) -> tuple[Judgment, CallMeta]:
        if query.clause in self.script:
            result = self.script[query.clause]
            if result is None:
                raise ModelFailure
        elif query.clause is ClauseKey.GOVERNING_LAW and SAMPLE in query.contract_text:
            result = Judgment(Presence.PRESENT, (SAMPLE,), 0.96, "", True)
        elif query.clause is ClauseKey.CAP_ON_LIABILITY:
            result = Judgment(Presence.UNCERTAIN, (), 0.5, "", True)
        else:
            result = Judgment(
                Presence.ABSENT,
                (),
                0.72 if query.clause is ClauseKey.ANTI_ASSIGNMENT else 0.9,
                "",
                True,
            )
        return result, CallMeta("fake", "mock-v1", 0, 0, 0, False)


def evaluate(judge: Judge, query: Query) -> dict | None:
    try:
        decision, _ = judge.judge(query)
    except ModelFailure:
        return None
    return checked_result(decision, query)


def checked_result(decision: Judgment, query: Query) -> dict:
    spans = locate(decision.quotes, query.contract_text)
    checked, initial, reason = route.decide(decision, spans, 0)
    return dict(
        present=checked.present.value,
        confidence=checked.confidence,
        spans=[asdict(s) for s in spans],
        initial_route=initial.value,
        initial_reason=reason,
    )


def record(item: Item) -> Record:
    """Transient service record. Never persisted as an experimental run."""
    data = item.judgment
    spans = tuple(Span(**s) for s in data["spans"]) if data else ()
    decision = (
        Judgment(
            Presence(data["present"]), tuple(s.quote for s in spans), data["confidence"], "", True
        )
        if data
        else None
    )
    return Record(
        run_id=f"service-{item.job_id}",
        query_id=f"{item.job_id}::{item.clause}",
        contract_id=str(item.job_id),
        clause=ClauseKey[item.clause],
        status=Status.OK if data else Status.LLM_ERROR,
        judgment=decision,
        spans=spans,
        route=Route(data["initial_route"]) if data else None,
        review_reason=data["initial_reason"] if data else None,
        model="fake",
        commit="service-local",
        prompt_hash="mock-v1",
        input_tokens=0,
        output_tokens=0,
        latency_ms=0,
        cached=False,
        created_at=item.completed_at.isoformat(),
        error_detail=item.error_code,
    )


def allocation(job: Job, items: list[Item]) -> tuple[dict, dict]:
    """Return the summary and expected route/reason pair by clause without writing."""
    if {i.clause for i in items} != {c.name for c in ClauseKey} or any(
        i.status == "PENDING" for i in items
    ):
        raise ValueError("incomplete batch")
    rows = [record(i) for i in items]
    plan = budget.plan_review(
        rows,
        budget.ReviewBudget(job.effective_max_reviews),
        strategy=budget.Strategy.CONFIDENCE,
        seed=42,
    )
    human = {t.query_id: t.reason for t in plan.mandatory + plan.extra}
    routes = {}
    for row in rows:
        reason = human.get(row.query_id)
        choice = Route.TO_HUMAN if reason else Route.AUTO_PASS
        routes[row.clause.name] = (None if plan.shortfall else choice.value, reason)
    summary = dict(
        mandatory=len(plan.mandatory),
        extra=len(plan.extra),
        human=None if plan.shortfall else len(human),
        auto=None if plan.shortfall else len(plan.auto_ids),
        shortfall=plan.shortfall,
    )
    return summary, routes


def assign(job: Job, items: list[Item]) -> None:
    summary, routes = allocation(job, items)
    for item in items:
        item.review_route, item.review_reason = routes[item.clause]
    job.status = "BUDGET_INFEASIBLE" if summary["shortfall"] else "PLANNED"
    job.result_summary = summary


def audit(items: list[Item]) -> dict:
    """Only reserved calls with no validated counters contribute to unknown usage."""
    return dict(
        reserved=sum(i.call_id is not None for i in items),
        responses=sum(i.call_state == "RESPONSE" for i in items),
        known_input=sum(i.input_tokens for i in items if i.input_tokens is not None),
        known_output=sum(i.output_tokens for i in items if i.output_tokens is not None),
        unknown=sum(i.call_id is not None and i.input_tokens is None for i in items),
    )


def call_details(item: Item) -> dict:
    return dict(
        state=item.call_state,
        call_id=item.call_id,
        claim_version=item.call_version,
        reserved_at=item.reserved_at,
        prompt_hash=item.prompt_hash,
        latency_ms=item.latency_ms,
        usage_known=item.input_tokens is not None,
        input_tokens=item.input_tokens,
        output_tokens=item.output_tokens,
        **(
            dict(
                reserve_micro=item.reserve_micro,
                estimated_micro=item.estimated_micro,
                cached_tokens=item.cached_tokens,
            )
            if item.reserve_micro is not None
            else {}
        ),
    )


def cost_audit(job: Job, batch: list[Item]) -> dict:
    settled = sum(i.estimated_micro for i in batch if i.estimated_micro is not None)
    held = sum(
        i.reserve_micro for i in batch if i.reserve_micro is not None and i.estimated_micro is None
    )
    return dict(
        estimated_micro=settled,
        held_micro=held,
        unpriced=sum(i.reserve_micro is not None and i.estimated_micro is None for i in batch),
        remaining_micro=job.execution["budget_micro"] - settled - held,
        known_cached=sum(i.cached_tokens or 0 for i in batch),
        assumed_misses=sum(
            i.cached_tokens is None and i.estimated_micro is not None for i in batch
        ),
        bill_micro=None,
    )
