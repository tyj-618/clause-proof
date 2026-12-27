"""CP-R01. Independent synthetic counterexamples, no network."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
import test_cli as ui
import test_route as rt
import test_runner as fx

from clauseproof import cli, judge, route, runner, storage
from clauseproof.models import ClauseKey, Presence, Route

A, B = list(ClauseKey)[:2]


def invoke(folder: Path, fake: fx.FakeJudge, **kw) -> Path:
    return runner.run(
        out_dir=folder,
        judge=fake,
        queries=kw.get("queries", fx.make_queries(2)),
        thresholds=dict.fromkeys(ClauseKey, kw.get("threshold", 0.8)),
        run_meta=kw.get("meta", fx.make_meta(2)),
    )


def rejected(folder: Path, **kw) -> None:
    fake = fx.FakeJudge()

    def snapshot() -> dict:
        return {p.name: p.read_bytes() for p in folder.iterdir()}

    before = snapshot()
    with pytest.raises((ValueError, RuntimeError)):
        invoke(folder, fake, **kw)
    assert not fake.calls
    assert snapshot() == before


@pytest.mark.parametrize(
    "change",
    [
        {"model": "new"},
        {"config_digest": "new"},
        {"seed": 9},
        {"commit": "different"},
        {"strategy": "other"},
        {"split": "report"},
        {"n_contracts": 8},
        {"n_queries": 8},
    ],
)
def test_incompatible_meta(tmp_path: Path, change: dict) -> None:
    invoke(tmp_path, fx.FakeJudge())
    rejected(tmp_path, meta=replace(fx.make_meta(2), **change))


def test_identity_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    q, r, s = fx.make_queries(3)
    rejected(tmp_path, queries=[q, q])
    invoke(tmp_path, fx.FakeJudge())
    rejected(tmp_path, threshold=0.7)
    rejected(tmp_path, queries=[q, s])
    rejected(tmp_path, queries=[q, replace(r, contract_text="changed")])
    with monkeypatch.context() as patch:
        patch.setattr(route, "POLICY_VERSION", "different")
        rejected(tmp_path)
    monkeypatch.setattr(judge, "build_prompt", lambda query: ("revised", query.contract_text))
    rejected(tmp_path)


@pytest.mark.parametrize(
    "case",
    [
        "duplicate",
        "foreign",
        "run_id",
        "model",
        "commit",
        "contract_id",
        "clause",
        "no-meta",
        "no-data",
        "empty",
        "tail",
        "bad-meta",
        "legacy",
        "no-newline",
    ],
)
def test_bad_resume(tmp_path: Path, case: str) -> None:
    p = invoke(tmp_path, fx.FakeJudge())
    m = p.with_suffix(".meta.json")
    first = p.read_text().splitlines()[0]
    row = json.loads(first)
    if case == "no-meta":
        m.unlink()
    elif case == "no-data":
        p.unlink()
    elif case == "empty":
        p.write_text("")
    elif case == "bad-meta":
        m.write_text("{")
    elif case == "legacy":
        storage.write_meta(m, fx.make_meta(2))
    elif case == "tail":
        p.write_text(first + '\n{"x":')
    elif case == "no-newline":
        p.write_text(first)
    elif case == "duplicate":
        p.write_text((first + "\n") * 2)
    else:
        if case == "foreign":
            row.update(contract_id="Z", query_id="Z::GOVERNING_LAW")
        else:
            row[case] = B.value if case == "clause" else "different"
        p.write_text(json.dumps(row) + "\n")
    rejected(tmp_path)


def test_started_at_and_failed_preserved(tmp_path: Path) -> None:
    q = fx.make_queries(2)[0]
    p = invoke(tmp_path, fx.FakeJudge(fail_ids={q.query_id}))
    old = p.with_suffix(".meta.json").read_bytes()
    fingerprint = json.loads(old)["fingerprint"]
    assert fingerprint and all(r.run_fingerprint == fingerprint for r in storage.read_records(p))
    j = fx.FakeJudge()
    invoke(tmp_path, j, meta=replace(fx.make_meta(2), started_at="later"))
    assert not j.calls and p.with_suffix(".meta.json").read_bytes() == old


def test_budget_counterexample() -> None:
    rows = []
    gold = {}
    for i in range(8):
        c = A if i < 5 else B
        k = f"C{i}::{c.name}"
        rows.append(replace(rt._record(c, k, Presence.ABSENT, 0.5), contract_id=f"C{i}"))
        gold[k] = rt._gold(k, i != 7)
    small, exact = route.sweep(rows, gold, review_rates=[2 / 8, 3 / 8])
    assert small.actual_review_rate == 0
    assert exact.thresholds[A] == 0 and exact.thresholds[B] == 1
    assert exact.actual_review_rate == 3 / 8 and exact.auto_pass_accuracy == 0
    gold[rows[-1].query_id] = rt._gold(rows[-1].query_id, True)
    tie = route.select_thresholds(rows[::-1], gold, target_review_rate=5 / 8)
    assert tie[A] == 1 and tie[B] == 0
    none = {k: rt._gold(k, False) for k in gold}
    assert set(route.select_thresholds(rows, none, target_review_rate=1).values()) == {0}


def test_mixed_floor_and_replay(tmp_path: Path) -> None:
    rows = list(storage.read_records(invoke(tmp_path, fx.FakeJudge())))
    gold = {r.query_id: rt._gold(r.query_id, True) for r in rows}
    with pytest.raises(ValueError, match="不可约"):
        route.select_thresholds(rows, gold, target_review_rate=0.99)
    assert route.sweep(rows, gold, review_rates=[1])[0].actual_review_rate == 1
    assert cli._point_on(rows, gold, dict.fromkeys(ClauseKey, 0), 1).auto_pass_accuracy is None


@pytest.mark.parametrize(
    ("quotes", "verdict"),
    [((ui._GL_QUOTE, "missing"), "有"), (("missing",), "模糊"), ((" ",), "模糊")],
)
def test_ask_batch_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quotes: tuple, verdict: str
) -> None:
    out = ui._run_eval(monkeypatch, tmp_path, ui._uniform(replace(ui._present(1), quotes=quotes)))
    p = tmp_path / "one.txt"
    p.write_text(ui._TEXT)
    res = ui.cli_runner.invoke(cli.app, ["ask", "--file", str(p), "--clause", A.value])
    assert res.exit_code == 0 and "路由   转人工" in res.output
    assert f"判定   {verdict}" in res.output
    r = next(storage.read_records(out / "t-run.jsonl"))
    assert r.route is Route.TO_HUMAN and r.judgment.quotes == quotes
    assert r.judgment.present is (Presence.PRESENT if verdict == "有" else Presence.UNCERTAIN)
    assert r.review_reason == ("mixed_invalid" if len(quotes) == 2 else "all_invalid")


@pytest.mark.parametrize("copy", [False, True])
def test_same_curve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, copy: bool) -> None:
    out = ui._run_eval(monkeypatch, tmp_path, ui._uniform(ui._absent(0.9)))
    p = out / "t-run.jsonl"
    s = p
    if copy:
        s = out / "copy.jsonl"
        s.write_bytes(p.read_bytes())
        s.with_suffix(".meta.json").write_bytes(p.with_suffix(".meta.json").read_bytes())
    result = ui.cli_runner.invoke(
        cli.app, ["report", "--run", str(p), "--curve", "--thresholds-from", str(s)]
    )
    assert result.exit_code == 1 and "重叠" in result.output and "曲线：" not in result.output


def test_partition_checks() -> None:
    def group(*pairs):
        rows = [
            replace(rt._record(c, f"{k}::{c.name}", Presence.ABSENT, 0.9), contract_id=k)
            for k, c in pairs
        ]
        return rows, {r.query_id: rt._gold(r.query_id, False) for r in rows}

    fit = group(("one", A), ("two", B))
    ev = group(("three", A))
    for other in (
        group(),
        group(("one", B)),
        group(("two", B), ("three", A)),
        group(("z", A), ("z", A)),
    ):
        with pytest.raises(ValueError):
            cli._curve_points(*fit, *other, [0.5])
    with pytest.raises(ValueError):
        cli._curve_points([], {}, *ev, [0.5])
    assert cli._curve_points(*fit, *ev, [0.5])[0].auto_pass_accuracy == 1


@pytest.mark.parametrize("case", ["partial", "duplicate", "contract_id", "clause", "empty"])
def test_report_integrity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    out = ui._run_eval(monkeypatch, tmp_path, ui._uniform(ui._absent(0.9)))
    p = out / "t-run.jsonl"
    rows = list(map(json.loads, p.read_text().splitlines()))
    if case == "empty":
        rows = []
    elif case == "partial":
        rows.pop()
    elif case == "duplicate":
        rows[-1] = rows[0]
    else:
        rows[0][case] = B.value if case == "clause" else "spoof"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    res = ui.cli_runner.invoke(cli.app, ["report", "--run", str(p)])
    assert res.exit_code == 1 and "宏平均" not in res.output


def test_threshold_survives_storage(tmp_path: Path) -> None:
    j = replace(fx._FIXED_JUDGMENT, quotes=("Alpha Corp",), confidence=0.79999)
    rows = list(storage.read_records(invoke(tmp_path, fx.FakeJudge(judgment=j))))
    assert rows[0].route is Route.TO_HUMAN
    assert route.replay(rows[0], 0.8).route is Route.TO_HUMAN
    assert route.decide(replace(j, confidence=0.8), rows[0].spans, 0.8)[1] is Route.AUTO_PASS


def test_atomic_meta_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = invoke(tmp_path, fx.FakeJudge()).with_suffix(".meta.json")
    before = path.read_bytes()

    def fail(*args):
        raise OSError("injected")

    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(RuntimeError, match="injected"):
        storage.write_meta(path, fx.make_meta(9))
    assert path.read_bytes() == before and len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize("case", ["threshold", "config", "middle", "failure", "missing", "whole"])
def test_d01_run_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Two real runs, same six queries. Only threshold or configuration changes."""
    ui._install_cuad(monkeypatch, tmp_path)
    queries = cli.dataset.build_queries(split="dev", n_contracts=1, seed=42)
    meta = replace(fx.make_meta(6), model="glm-5.3", n_contracts=1)
    failed = {queries[2].query_id} if case == "failure" else set()

    def execute(folder: str, threshold: float, definition=meta) -> Path:
        fake = ui.FakeJudge(ui._uniform(ui._absent(0.9)), fail_ids=frozenset(failed))
        return invoke(
            tmp_path / folder, fake, queries=queries, meta=definition, threshold=threshold
        )

    a = execute("a", 0.8)
    if case == "config":
        b = execute("b", 0.8, replace(meta, config_digest="alternative"))
    else:
        b = execute("b", 0.95)
    assert (
        storage.read_meta(a.with_suffix(".meta.json")).fingerprint
        != storage.read_meta(b.with_suffix(".meta.json")).fingerprint
    )
    left = a.read_bytes().splitlines(keepends=True)
    right = b.read_bytes().splitlines(keepends=True)
    assert len(left) == len(right) == 6
    if case in ("threshold", "config"):
        assert json.loads(left[0])["route"] == "auto_pass"
        assert json.loads(right[0])["route"] == ("auto_pass" if case == "config" else "to_human")
        left = right[:1]
    elif case == "missing":
        row = json.loads(left[2])
        row.pop("run_fingerprint", None)
        left[2] = (json.dumps(row) + "\n").encode()
    elif case == "whole":
        left = right
    else:
        if case == "failure":
            assert json.loads(right[2])["status"] == "llm_error"
        left[2] = right[2]
    a.write_bytes(b"".join(left))
    if len(left) == 6:
        result = ui.cli_runner.invoke(cli.app, ["report", "--run", str(a)])
        assert result.exit_code == 1 and "指纹" in result.output
        assert "complete" not in result.output and "宏平均" not in result.output
    m = a.with_suffix(".meta.json")
    before = (a.read_bytes(), m.read_bytes())
    retry = Mock(wraps=ui.FakeJudge(ui._uniform(ui._absent(0.9)), fail_ids=frozenset(failed)))
    with pytest.raises(ValueError, match="指纹"):
        invoke(a.parent, retry, queries=queries, meta=meta)
    retry.judge.assert_not_called()
    assert (a.read_bytes(), m.read_bytes()) == before


def test_d01_unicode_resume(tmp_path: Path) -> None:
    text = "中文\u2028甲\u2029乙\u0085丙\n\t尾"
    queries = tuple(replace(q, contract_text=text) for q in fx.make_queries(2))
    judgment = replace(fx._FIXED_JUDGMENT, quotes=(text,), raw_output=text)
    path = invoke(tmp_path, fx.FakeJudge(judgment=judgment), queries=queries)
    first = path.read_bytes().split(b"\n")[0] + b"\n"
    path.write_bytes(first)
    j = fx.FakeJudge(judgment=judgment)
    invoke(tmp_path, j, queries=queries)
    assert j.calls == [queries[1].query_id] and path.read_bytes().startswith(first)
    rows = list(storage.read_records(path))
    assert len(rows) == 2 and all(r.judgment == judgment and r.spans[0].quote == text for r in rows)
