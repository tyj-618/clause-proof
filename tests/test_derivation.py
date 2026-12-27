"""Offline regression cases for CP-011 and CP-012. Only tmp_path is writable."""

import json
import os
from pathlib import Path

import pytest
import test_cli as ui

from clauseproof import cli, judge, storage
from clauseproof.locate import locate
from clauseproof.models import Presence, Route


@pytest.mark.parametrize(
    "blank", ["", " ", "   ", "\t", "\n", "\r\n", "\u00a0", "\u3000", " \t\n\u3000"]
)
def test_blank_evidence(blank: str) -> None:
    (span,) = locate([blank], "a" + blank + "b")
    assert not span.valid and span.matched == "none" and span.occurrences == 0
    raw = json.dumps({"present": "present", "quotes": [blank], "confidence": 1})
    parsed = judge.parse_response(raw)
    assert parsed.present is Presence.UNCERTAIN
    assert parsed.quotes == (blank,) and parsed.raw_output == raw


def test_mixed_blank_through_batch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    quotes = [ui._GL_QUOTE, " "]
    parsed = judge.parse_response(
        json.dumps({"present": "present", "quotes": quotes, "confidence": 1})
    )
    assert parsed.present is Presence.PRESENT and list(parsed.quotes) == quotes
    out = ui._run_eval(monkeypatch, tmp_path, ui._uniform(parsed))
    rows = list(storage.read_records(out / "t-run.jsonl"))
    assert len(rows) == 6
    for r in rows:
        assert r.route is Route.TO_HUMAN and r.review_reason == "mixed_invalid"
        assert [s.valid for s in r.spans] == [True, False]
    text = "X fee\n  cap Y"
    for span in locate(["fee cap", "fee\n  cap"], text):
        assert span.valid and text[span.start : span.end] == "fee\n  cap"


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    ui._install_cuad(monkeypatch, tmp_path, n_contracts=8)
    ui._install(monkeypatch, ui._uniform(ui._absent(0.8)))
    args = ui._eval_args(tmp_path, run_id="baseline")
    args[args.index("--n-contracts") + 1] = "8"
    res = ui.cli_runner.invoke(cli.app, args)
    assert res.exit_code == 0, res.output
    return tmp_path / "baseline.jsonl"


def snapshot(folder: Path) -> dict:
    return {
        p.name: (p.is_symlink(), p.read_bytes() if p.exists() else None) for p in folder.iterdir()
    }


@pytest.mark.parametrize(
    "case",
    [
        "source-fit",
        "source-eval",
        "same",
        "first",
        "second",
        "meta",
        "alias",
        "symbolic",
        "hard",
        "parent",
        "separator",
        "blank",
        "dangling",
        "input-alias",
    ],
)
def test_protect_every_path(pool: Path, case: str) -> None:
    from split_by_contract import split

    fit, ev = "fit", "eval"
    if case == "source-fit":
        fit = "baseline"
    if case == "source-eval":
        ev = "baseline"
    if case == "same":
        ev = fit
    if case == "alias":
        ev = "./fit"
    if case == "blank":
        ev = " "
    if case == "parent":
        ev = ".."
    if case == "separator":
        ev = "dir\\child"
    if case in {"first", "second", "meta"}:
        name = {"first": "fit.jsonl", "second": "eval.jsonl", "meta": "eval.meta.json"}[case]
        pool.with_name(name).write_bytes(b"prior")
    if case == "symbolic":
        pool.with_name("eval.jsonl").symlink_to(pool)
    if case == "dangling":
        pool.with_name("eval.meta.json").symlink_to("absent")
    if case == "hard":
        os.link(pool.with_suffix(".meta.json"), pool.with_name("eval.meta.json"))
    if case == "input-alias":
        pool.with_suffix(".meta.json").unlink()
        os.link(pool, pool.with_suffix(".meta.json"))
    before = snapshot(pool.parent)
    try:
        with pytest.raises((ValueError, FileExistsError)):
            split(pool, fit, ev)
    finally:
        assert snapshot(pool.parent) == before


def test_new_derivatives(pool: Path) -> None:
    from split_by_contract import split

    before = pool.read_bytes()
    fit, ev = split(pool, "fit", "ev")
    assert pool.read_bytes() == before
    ids = []
    for p in (fit, ev):
        rows = list(storage.read_records(p))
        m = storage.read_meta(p.with_suffix(".meta.json"))
        assert m.run_id == p.stem and m.parent_run_id == "baseline" and m.fingerprint is None
        assert (m.n_contracts, m.n_queries) == (8, 48)
        ids.append({r.contract_id for r in rows})
        assert m.actual_contracts == len(ids[-1]) and m.actual_queries == len(rows) > 0
        assert all(r.run_id == "baseline" for r in rows)
    assert not ids[0] & ids[1] and len(ids[0] | ids[1]) == 8
    old = snapshot(pool.parent)
    retry = ui._eval_args(pool.parent, run_id="fit")
    retry[retry.index("--n-contracts") + 1] = "8"
    result = ui.cli_runner.invoke(cli.app, retry)
    assert result.exit_code == 1 and "指纹" in result.output
    assert snapshot(pool.parent) == old
    cmd = ["report", "--run", str(ev), "--curve", "--thresholds-from", str(fit)]
    res = ui.cli_runner.invoke(cli.app, cmd)
    assert res.exit_code == 0 and "subset" in res.output
    ev.write_bytes(b"".join(ev.read_bytes().splitlines(keepends=True)[:-1]))
    res = ui.cli_runner.invoke(cli.app, cmd)
    assert res.exit_code == 1 and "partial" in res.output and "曲线：" not in res.output


def test_recompute_never_overwrites(pool: Path) -> None:
    from recompute_spans import recompute

    p = recompute(pool)
    assert p != pool and p.is_file()
    before = snapshot(pool.parent)
    try:
        with pytest.raises(FileExistsError):
            recompute(pool)
    finally:
        assert snapshot(pool.parent) == before
    meta = storage.read_meta(p.with_suffix(".meta.json"))
    assert meta.policy == "cp-r01-v1" and meta.parent_run_id == "baseline"
    assert meta.fingerprint is None and meta.actual_queries == 48


def test_d01_reject_before_deriving(pool: Path) -> None:
    from recompute_spans import recompute
    from split_by_contract import split

    data = pool.read_bytes().splitlines(keepends=True)
    # 同一运行名、同一采样池，在另一个临时目录中生成不同阈值的合法记录。
    other = pool.parent / "other"
    args = ui._eval_args(other, run_id="baseline", threshold=0.95)
    args[args.index("--n-contracts") + 1] = "8"
    assert ui.cli_runner.invoke(cli.app, args).exit_code == 0
    data[2] = (other / pool.name).read_bytes().splitlines(keepends=True)[2]
    pool.write_bytes(b"".join(data))
    before = {p: p.read_bytes() for p in pool.parent.rglob("*") if p.is_file()}
    for action in (lambda: split(pool, "fit", "eval"), lambda: recompute(pool)):
        with pytest.raises(ValueError, match="指纹"):
            action()
        assert {p: p.read_bytes() for p in pool.parent.rglob("*") if p.is_file()} == before


def test_d01_derived_provenance(pool: Path) -> None:
    from recompute_spans import recompute
    from split_by_contract import split

    original = storage.read_meta(pool.with_suffix(".meta.json"))
    replay = recompute(pool)
    fit, ev = split(replay, "fit", "eval")
    for path in (replay, fit, ev):
        meta = storage.read_meta(path.with_suffix(".meta.json"))
        assert meta.fingerprint is None and meta.origin_fingerprint == original.fingerprint
        assert all(r.run_fingerprint == original.fingerprint for r in storage.read_records(path))
    cmd = ["report", "--run", str(ev), "--curve", "--thresholds-from", str(fit)]
    assert ui.cli_runner.invoke(cli.app, cmd).exit_code == 0
    for path in (fit, ev):
        original_bytes = path.read_bytes()
        lines = original_bytes.splitlines(keepends=True)
        row = json.loads(lines[1])
        row.pop("run_fingerprint")
        lines[1] = (json.dumps(row) + "\n").encode()
        path.write_bytes(b"".join(lines))
        result = ui.cli_runner.invoke(cli.app, cmd)
        assert result.exit_code == 1 and "指纹" in result.output
        assert "曲线：" not in result.output and "宏平均" not in result.output
        path.write_bytes(original_bytes)
