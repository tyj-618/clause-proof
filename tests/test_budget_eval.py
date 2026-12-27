from pathlib import Path

import pytest
from test_budget import row
from test_metrics import make_record
from test_risk import labels

from clauseproof.models import ClauseKey, Status


@pytest.fixture
def ex(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import budget_experiment

    return budget_experiment


def test_folds(ex):
    rows = [make_record(f"{i:02}::{c.name}", clause=c) for i in range(50) for c in ClauseKey]

    def ids(rows):
        return {r.contract_id for r in rows}

    seen = set()
    parts = list(ex.folds(rows))
    assert [ids(b) for _, b in parts] == [ids(b) for _, b in ex.folds(rows[::-1])]
    assert ids(parts[0][1]) == {"25", "23", "19", "11", "04", "45", "26", "09", "29", "16"}
    for train, test in parts:
        assert len(train) == 240 and len(test) == 60 and len(ids(test)) == 10
        assert not ids(test) & (seen | ids(train))
        seen.update(ids(test))
    assert seen == ids(rows)
    with pytest.raises(ValueError, match="六类"):
        list(ex.folds(rows[:-1]))
    with pytest.raises(ValueError, match="重叠"):
        ex.evaluate(rows[:1], rows[1:], {}, {})


def test_eval_labels_and_pool(ex, monkeypatch):
    monkeypatch.setattr(ex, "RATES", (20, 50))
    train = [row("a"), row("b", confidence=0.1)]
    test = [row(str(i), confidence=0.8) for i in range(10)]
    ranks = {r.contract_id: i for i, r in enumerate(train + test)}

    def run(rows, wrong):
        return ex.evaluate(train, rows, labels(train + rows, wrong | {"a"}), ranks)

    a = run(test, set())
    b = run(test, {str(i) for i in range(10)})
    for strategy, stats in a["rates"]["20"]["strategies"].items():
        other = b["rates"]["20"]["strategies"][strategy]
        assert stats["selected"] == other["selected"] and len(stats["selected"]) == 2
        assert stats["auto_wrong"] == 0 and stats["capture"] is None
        assert other["auto_wrong"] == 8 and other["hit"] == 1
    c = run([row(str(i), status=Status.LLM_ERROR) for i in range(2)] + test[2:5], {"2", "3", "4"})
    pooled = ex.pool([a, c])
    assert pooled["20"]["feasible_folds"] == [1] and pooled["20"]["infeasible_samples"] == 5
    assert pooled["50"]["feasible_samples"] == 15
    for s in pooled["50"]["strategies"].values():
        assert s["auto"] == 8 and s["accuracy"] == 5 / 8 and s["actual_review_rate"] == 7 / 15
    assert ex.pool([c])["20"]["strategies"] == {}
    assert ex.measures(2, 2, 2, 0, [0] * 21)["accuracy"] is None
