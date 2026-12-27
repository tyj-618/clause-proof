"""合成批次及 CLI 反例。"""

import json
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest
import test_cli as ui
from test_metrics import make_record

from clauseproof.budget import ReviewBudget, Strategy, plan_review
from clauseproof.models import Presence, Route, Span, Status


def row(name, **kwargs):
    return make_record(f"{name}::GOVERNING_LAW", **kwargs)


def test_decimal_floor():
    assert ReviewBudget(review_rate=0.29).limit(100) == 29
    assert ReviewBudget(review_rate=0.25).limit(162) == 40
    assert ReviewBudget(review_rate=0.333).limit(3) == 0
    assert ReviewBudget(review_rate=Decimal("0.4999999999999999999999999999999")).limit(2) == 0


@pytest.mark.parametrize(
    "limit",
    [
        ReviewBudget(),
        ReviewBudget(0, 0),
        ReviewBudget(-1),
        ReviewBudget(2),
        ReviewBudget(True),
        ReviewBudget(1.0),
        ReviewBudget(None, False),
        ReviewBudget(None, -0.1),
        ReviewBudget(None, 1.01),
        ReviewBudget(None, float("inf")),
        ReviewBudget(None, float("nan")),
    ],
)
def test_invalid(limit):
    with pytest.raises(ValueError):
        plan_review([row("a")], limit)


def test_batch_integrity():
    r = row("a")
    for rows in (
        [],
        [r, r],
        [replace(r, contract_id="b")],
        [replace(r, spans=(Span("other", None, None, False, 0, "none"),))],
    ):
        with pytest.raises(ValueError):
            plan_review(rows, ReviewBudget(0))


def test_capacity_and_mandatory():
    bad = Span("bad", None, None, False, 0, "none")
    good = Span("ok", 0, 2, True, 1, "exact")
    forced = [
        row("a", status=Status.LLM_ERROR),
        row("b", present=Presence.UNCERTAIN, quotes=()),
        row("c", quotes=("bad",), spans=(bad,)),
        row("d", quotes=("ok", "bad"), spans=(good, bad)),
        row("e", quotes=(" ",), confidence=1),
    ]
    low = replace(row("f", confidence=0.1), route=Route.TO_HUMAN, review_reason="low_confidence")
    high = row("g", confidence=0.99, present=Presence.ABSENT, quotes=())
    rows = [*forced, low, high]
    before = deepcopy(rows)
    for b in (4, 5, 6, 7):
        p = plan_review(rows, ReviewBudget(b))
        assert [t.query_id for t in p.mandatory] == [r.query_id for r in forced]
        assert [t.reason for t in p.mandatory][1:] == [
            "uncertain",
            "all_invalid",
            "mixed_invalid",
            "all_invalid",
        ]
        if b == 4:
            assert p.status == "BUDGET_INFEASIBLE" and p.reason and p.shortfall == 1
            assert p.auto_ids is None and p.extra == ()
        else:
            assert p.status == "FEASIBLE" and not p.shortfall
            assert [t.query_id for t in p.extra] == [low.query_id, high.query_id][: b - 5]
            assert p.auto_ids == (low.query_id, high.query_id)[b - 5 :]
    assert rows == before


@pytest.mark.parametrize("strategy", [Strategy.CONFIDENCE, Strategy.RANDOM])
def test_equal_boundary(strategy):
    rows = [row(i) for i in range(20)]

    def plan(items, seed):
        return plan_review(items, ReviewBudget(7), strategy=strategy, seed=seed)

    p = plan(rows, 42)
    assert p == plan(rows[::-1], 42)
    assert p.extra != plan(rows, 1).extra
    assert len(p.extra) == 7 and len(p.auto_ids) == 13
    assert {t.query_id for t in p.extra} | set(p.auto_ids) == {r.query_id for r in rows}


def test_extremes_precision():
    rows = [row("a", confidence=0.900000000001), row("b", confidence=0.9)]
    for limit in (ReviewBudget(0), ReviewBudget(None, 0)):
        assert plan_review(rows, limit).auto_ids == (rows[1].query_id, rows[0].query_id)
    for limit in (ReviewBudget(2), ReviewBudget(None, 1)):
        assert plan_review(rows, limit).auto_ids == ()


def test_plan_cli(tmp_path, monkeypatch):
    path = ui._run_eval(monkeypatch, tmp_path, ui._uniform(ui._absent(0.9))) / "t-run.jsonl"
    args = ["plan-review", "--run", str(path), "--max-reviews", "1", "--details"]
    result = ui.cli_runner.invoke(ui.app, args)
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["human"] == 1 and len(data["tasks"]) == 1
    assert set(data["tasks"][0]) == {"query_id", "reason", "confidence", "risk"}
    assert ui.cli_runner.invoke(ui.app, args + ["--review-rate", ".5"]).exit_code == 1
    assert (
        ui.cli_runner.invoke(
            ui.app, args + ["--fit", str(path), "--strategy", "SMOOTHED_RISK"]
        ).exit_code
        == 1
    )
    path.write_text("")
    assert ui.cli_runner.invoke(ui.app, args).exit_code == 1


def test_report_split_rejected_before_records(tmp_path, monkeypatch):
    path = ui._run_eval(monkeypatch, tmp_path, ui._uniform(ui._absent(0.9))) / "t-run.jsonl"
    meta = ui.storage.read_meta(path.with_suffix(".meta.json"))
    monkeypatch.setattr(ui.storage, "read_meta", lambda _: replace(meta, split="report"))
    monkeypatch.setattr(ui.storage, "read_records", lambda _: pytest.fail("读取了 report"))
    with pytest.raises(ValueError, match="dev"):
        ui.cli.load_dev_sample(path)


def test_cli_shortfall(tmp_path, monkeypatch):
    path = (
        ui._run_eval(
            monkeypatch, tmp_path, ui._uniform(ui._present(0.99, "missing synthetic evidence"))
        )
        / "t-run.jsonl"
    )
    result = ui.cli_runner.invoke(ui.app, ["plan-review", "--run", str(path), "--review-rate", "0"])
    data = json.loads(result.stdout)
    assert data["status"] == "BUDGET_INFEASIBLE"
    assert data["auto"] is None and data["human"] is None
    assert data["shortfall"] == len(data["tasks"]) > 0
