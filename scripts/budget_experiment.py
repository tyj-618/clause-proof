"""历史 dev 离线重放。固定折、主种子和敏感性种子，输出匿名复算材料。"""

import argparse
import json
import random
from collections import Counter
from pathlib import Path
from statistics import mean, pstdev

from clauseproof import risk, route
from clauseproof.budget import ReviewBudget, Strategy, anonymous_id, plan_review
from clauseproof.cli import load_dev_sample
from clauseproof.models import ClauseKey, Presence, Record

RATES = (10, 15, 20, 25, 30, 40, 50)
MAIN = 42
SEEDS = tuple(range(20))


def folds(rows: list[Record]):
    ids = sorted({r.contract_id for r in rows})
    if len(ids) != 50 or Counter((r.contract_id, r.clause) for r in rows) != Counter(
        (i, c) for i in ids for c in ClauseKey
    ):
        raise ValueError("五折实验要求 50 份合同各含六类唯一查询")
    random.Random(42).shuffle(ids)
    for start in range(0, 50, 10):
        held = set(ids[start : start + 10])
        yield (
            [r for r in rows if r.contract_id not in held],
            [r for r in rows if r.contract_id in held],
        )


def ratio(a, b):
    return a / b if b else None


def measures(n, b, m, initial, errors):
    wrong = errors[0]
    caught = initial - wrong
    return dict(
        total=n,
        budget=b,
        mandatory=m,
        extra=b - m,
        human=b,
        actual_review_rate=b / n,
        auto=n - b,
        auto_wrong=wrong,
        accuracy=ratio(n - b - wrong, n - b),
        initial_wrong=initial,
        caught=caught,
        hit=ratio(caught, b - m),
        capture=ratio(caught, initial),
        seed_errors=errors[1:],
        mean=mean(errors[1:]),
        minimum=min(errors[1:]),
        maximum=max(errors[1:]),
        sd=pstdev(errors[1:]),
    )


def evaluate(train, test, labels, ranks):
    if {r.contract_id for r in train} & {r.contract_id for r in test}:
        raise ValueError("合同重叠")
    model = risk.fit(train, {r.query_id: labels[r.query_id] for r in train})
    required = plan_review(test, ReviewBudget(0)).mandatory
    forced = {t.query_id for t in required}
    result = dict(
        train=sorted({ranks[r.contract_id] for r in train}),
        test=sorted({ranks[r.contract_id] for r in test}),
        mandatory={anonymous_id(t.query_id): t.reason for t in required},
        prior=str(model.prior),
        rates={},
    )
    for percent in RATES:
        limit = ReviewBudget(review_rate=percent / 100)
        n, m = len(test), len(required)
        b = limit.limit(n)
        entry = dict(
            total=n,
            mandatory=m,
            budget=b,
            shortfall=max(0, m - b),
            available=max(0, b - m),
            status="BUDGET_INFEASIBLE" if m > b else "FEASIBLE",
            strategies={},
        )
        result["rates"][str(percent)] = entry
        for strategy in Strategy:
            plans = [
                plan_review(
                    test,
                    limit,
                    strategy=strategy,
                    seed=seed,
                    model=model if strategy is Strategy.SMOOTHED_RISK else None,
                )
                for seed in (MAIN, *SEEDS)
            ]
            if any(p.mandatory != required or p.status != entry["status"] for p in plans):
                raise RuntimeError("策略强制集合或可行性不一致")
            if m > b:
                continue
            # 标签只用于对已选定的计划事后评分。
            wrong = {
                r.query_id
                for r in test
                if r.query_id not in forced
                and labels[r.query_id].has_answer != (r.judgment.present is Presence.PRESENT)
            }
            errors = [len(wrong.intersection(p.auto_ids)) for p in plans]
            stats = measures(n, b, m, len(wrong), errors)
            stats["selected"] = [anonymous_id(t.query_id) for t in plans[0].extra]
            entry["strategies"][strategy.value] = stats
    return result


def pool(parts):
    pooled = {}
    for rate in map(str, RATES):
        rows = [p["rates"][rate] for p in parts]
        ok = [i for i, r in enumerate(rows, 1) if not r["shortfall"]]
        eligible = [rows[i - 1] for i in ok]
        n = sum(r["total"] for r in eligible)
        entry = dict(
            folds=len(rows),
            feasible_folds=ok,
            feasible_samples=n,
            infeasible_samples=sum(r["total"] for r in rows) - n,
            strategies={},
        )
        pooled[rate] = entry
        if not eligible:
            continue
        for strategy in Strategy:
            stats = [r["strategies"][strategy.value] for r in eligible]
            errors = [
                sum(col)
                for col in zip(*[[s["auto_wrong"], *s["seed_errors"]] for s in stats], strict=True)
            ]
            entry["strategies"][strategy.value] = measures(
                n,
                sum(s["budget"] for s in stats),
                sum(s["mandatory"] for s in stats),
                sum(s["initial_wrong"] for s in stats),
                errors,
            )
    return pooled


def references(train, train_gold, test, test_gold):
    def point(thresholds, target):
        p = route.point_on(test, test_gold, thresholds, target)
        return dict(
            thresholds={k.name: v for k, v in thresholds.items()},
            human=p.n_human,
            rate=p.actual_review_rate,
            auto=p.n_auto,
            wrong=p.n_auto_wrong,
            accuracy=p.auto_pass_accuracy,
        )

    out = {f"uniform_{v}": point(dict.fromkeys(ClauseKey, v), 0) for v in (0, 0.8, 0.9)}
    minimum = len(plan_review(train, ReviewBudget(0)).mandatory)
    for rate in RATES:
        key = f"greedy_{rate}"
        if minimum > len(train) * rate // 100:
            out[key] = dict(status="FIT_INFEASIBLE", mandatory=minimum)
        else:
            thresholds = route.select_thresholds(train, train_gold, target_review_rate=rate / 100)
            out[key] = point(thresholds, rate / 100)
    return out


def experiment():
    rows, gold = load_dev_sample(Path("results/m1-baseline-dev.spans-v3.jsonl"))
    train, tg = load_dev_sample(Path("results/m1-fit.jsonl"))
    test, eg = load_dev_sample(Path("results/m1-eval.jsonl"))
    if (
        (len(train), len(test)) != (138, 162)
        or {r.query_id: r for r in rows} != {r.query_id: r for r in train + test}
        or tg | eg != gold
    ):
        raise ValueError("M4 与 v3 来源不一致")
    ranks = {c: i for i, c in enumerate(sorted({r.contract_id for r in rows}))}
    parts = [evaluate(a, b, gold, ranks) for a, b in folds(rows)]
    tasks = {
        anonymous_id(r.query_id): dict(
            contract=ranks[r.contract_id],
            clause=r.clause.name,
            present=r.judgment.present.name if r.judgment else None,
            confidence=r.judgment.confidence if r.judgment else None,
            valid=[s.valid and bool(s.quote.strip()) for s in r.spans],
            gold=gold[r.query_id].has_answer,
        )
        for r in rows
    }
    return dict(
        main=MAIN,
        seeds=SEEDS,
        cuts=risk.CUTS,
        alpha=risk.ALPHA,
        fold_seed=42,
        contract_hashes=[anonymous_id(c) for c in sorted(ranks)],
        tasks=tasks,
        m4=evaluate(train, test, gold, ranks),
        folds=parts,
        pooled=pool(parts),
        references=references(train, tg, test, eg),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    data = experiment()
    with args.out.open("x", encoding="utf8") as f:
        json.dump(data, f, sort_keys=True, indent=1)
