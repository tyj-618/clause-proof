from fractions import Fraction

import pytest
from test_budget import row
from test_metrics import make_gold, make_record

from clauseproof import risk
from clauseproof.budget import ReviewBudget, Strategy, plan_review
from clauseproof.models import ClauseKey, Status

LAW = ClauseKey.GOVERNING_LAW


def labels(rows, wrong):
    return {
        r.query_id: make_gold(
            r.query_id,
            has_answer=r.contract_id not in wrong,
            spans=() if r.contract_id in wrong else ((0, 1),),
        )
        for r in rows
    }


def test_bins_smoothing_and_fallback():
    assert [risk.group(LAW, c)[1] for c in [0, 0.799, 0.8, 0.899, 0.90, 0.949, 0.95, 1]] == [
        0,
        0,
        1,
        1,
        2,
        2,
        3,
        3,
    ]
    rows = [
        row("a", confidence=0.8),
        row("b", confidence=0.84),
        row("c", confidence=1),
        row("d", status=Status.LLM_ERROR),
    ]
    model = risk.fit(rows, labels(rows, {"a", "d"}))
    assert model.prior == Fraction(1, 3)
    assert model.score(LAW, 0.85) == Fraction(13, 36)
    assert model.score(LAW, 0.95) == Fraction(10, 33)
    assert model.score(LAW, 0.79) == model.score(ClauseKey.ANTI_ASSIGNMENT, 0.8) == Fraction(1, 3)
    assert risk.fit(rows, labels(rows, {"c"})).score(LAW, 0.8) == Fraction(5, 18)
    with pytest.raises(ValueError, match="非强制"):
        risk.fit(rows[-1:], labels(rows, set()))


def test_order_and_contract_isolation():
    train = [row("a", confidence=1), row("b", confidence=0.2)]
    model = risk.fit(train, labels(train, {"a"}))

    def select(rows):
        return plan_review(rows, ReviewBudget(2), strategy=Strategy.SMOOTHED_RISK, model=model)

    rows = [row("x", confidence=0.3), row("y", confidence=0.1), row("z", confidence=0.95)]
    p = select(rows)
    assert [t.query_id for t in p.extra] == [rows[2].query_id, rows[1].query_id]
    assert [t.risk for t in p.extra] == [6 / 11, 5 / 11]
    assert select(rows[::-1]) == p
    with pytest.raises(ValueError, match="重叠"):
        select([make_record("a::ANTI_ASSIGNMENT", clause=ClauseKey.ANTI_ASSIGNMENT), *rows])
    with pytest.raises(ValueError, match="拟合来源"):
        plan_review(rows, ReviewBudget(1), strategy=Strategy.SMOOTHED_RISK)
