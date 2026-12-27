"""只读输入，在新 .cp-r01.jsonl 中重定位并按默认阈值重放，拒绝覆盖。"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from clauseproof import integrity, route, storage
from clauseproof.dataset import build_queries
from clauseproof.locate import locate
from clauseproof.models import Presence, Status
from clauseproof.storage import append_record, read_meta, read_records, write_meta


def _meta_path(run_path: Path) -> Path:
    """同名 meta 文件：foo.jsonl → foo.meta.json（同 cli 的派生规则）。"""
    return run_path.with_name(run_path.stem + ".meta.json")


def recompute(run_path: Path) -> Path:
    """重算一份运行的 spans 并应用 FR-2 降级，返回新 JSONL 路径。"""
    (out_path,) = storage.derivative_paths(run_path, run_path.stem + ".cp-r01")
    meta = read_meta(_meta_path(run_path))
    records = list(read_records(run_path))
    queries = build_queries(split=meta.split, n_contracts=meta.n_contracts, seed=meta.seed)
    text_by_query = {query.query_id: query.contract_text for query in queries}

    integrity.validate_sample(meta, records, set(text_by_query))
    definition = integrity.derived(meta, out_path.stem, records)
    out_path.touch(exist_ok=False)
    write_meta(
        _meta_path(out_path), replace(definition, policy=route.POLICY_VERSION), exclusive=True
    )
    print(f"离线重放 {route.POLICY_VERSION} 阈值 {route.DEFAULT_THRESHOLD}")
    n_total_spans = 0
    n_old_valid = 0
    n_exact = 0
    n_normalized = 0
    n_none = 0
    n_changed_records = 0
    n_downgraded = 0
    for record in records:
        new = record
        if record.status is Status.OK:
            spans = locate(record.judgment.quotes, text_by_query[record.query_id])
            new = route.replay(replace(record, spans=spans), route.DEFAULT_THRESHOLD)
            if (
                record.judgment.present is Presence.PRESENT
                and new.judgment.present is Presence.UNCERTAIN
            ):
                n_downgraded += 1
        new_spans = new.spans
        n_total_spans += len(new_spans)
        n_old_valid += sum(1 for span in record.spans if span.valid)
        n_exact += sum(1 for span in new_spans if span.matched == "exact")
        n_normalized += sum(1 for span in new_spans if span.matched == "normalized")
        n_none += sum(1 for span in new_spans if span.matched == "none")
        if new != record:
            n_changed_records += 1
        append_record(out_path, new)

    old_rate = n_old_valid / n_total_spans if n_total_spans else 0.0
    new_rate = (n_exact + n_normalized) / n_total_spans if n_total_spans else 0.0
    print(f"重算 spans：{run_path} → {out_path}（{len(records)} 条记录）")
    print(
        f"span 总数 {n_total_spans} · exact {n_exact} · normalized {n_normalized} · none {n_none}"
    )
    print(f"有效率 {old_rate:.3f} → {new_rate:.3f}（{new_rate - old_rate:+.3f}）")
    print(f"定位、判定、路由或原因有变化的记录 {n_changed_records}/{len(records)}")
    print(f"FR-2 降级 {n_downgraded} 条（PRESENT 且全部引用定位失败 → UNCERTAIN，转人工）")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="从旧 JSONL 重算 spans（三层匹配）并应用 FR-2 降级，不覆盖原件"
    )
    parser.add_argument("run", type=Path, help="既有运行的 JSONL 路径（同名 .meta.json 需存在）")
    args = parser.parse_args()
    recompute(args.run)


if __name__ == "__main__":
    main()
