"""把一份运行按合同哈希拆成拟合组与评估组（互斥合同），不修改原件。

M4 曲线（T-012 可选部分）用：阈值在拟合组上选择、在评估组上统计，两组合同
互斥，构成留出验证。产出 <fit_id>.jsonl 与 <eval_id>.jsonl（含同名 meta）：

- 记录全部字段原样保留（run_id 等仍指原运行，文件名即分组标记）
- meta 记录派生身份、实际规模和键摘要；split / n_contracts / seed / n_queries 保持原值 ——
  report 靠这几个字段重建 gold，改动会导致记录与 gold 错配
- 分组规则：sha256(contract_id) 的摘要整数取模 2，余 0 进拟合组、余 1 进评估组

用法：uv run python scripts/split_by_contract.py results/<run_id>.jsonl <fit_id> <eval_id>
"""

from __future__ import annotations

import argparse
from pathlib import Path

from clauseproof import dataset, integrity, storage
from clauseproof.models import Record
from clauseproof.storage import append_record, read_meta, read_records, write_meta


def _meta_path(run_path: Path) -> Path:
    """同名 meta 文件：foo.jsonl → foo.meta.json（同 cli 的派生规则）。"""
    return run_path.with_name(run_path.stem + ".meta.json")


def split(run_path: Path, fit_id: str, eval_id: str) -> tuple[Path, Path]:
    """按合同哈希把一份运行拆成两组，返回 (拟合组 JSONL, 评估组 JSONL) 路径。"""
    fit_path, eval_path = storage.derivative_paths(run_path, fit_id, eval_id)
    meta = read_meta(_meta_path(run_path))
    records = list(read_records(run_path))
    gold = dataset.load_gold(split=meta.split, n_contracts=meta.n_contracts, seed=meta.seed)
    integrity.validate_sample(meta, records, set(gold))
    groups: dict[str, list[Record]] = {"fit": [], "eval": []}
    contracts: dict[str, set[str]] = {"fit": set(), "eval": set()}
    for record in records:
        key = "fit" if integrity.is_fit(record.contract_id) else "eval"
        groups[key].append(record)
        contracts[key].add(record.contract_id)
    overlap = contracts["fit"] & contracts["eval"]
    if overlap:
        raise RuntimeError(
            "split_by_contract: 分组违反 合同互斥，期望 两组合同无交集，"
            f"实际 重叠 {sorted(overlap)[0]!r}"
        )
    outputs = [(fit_path, groups["fit"]), (eval_path, groups["eval"])]
    definitions = [integrity.derived(meta, path.stem, rows) for path, rows in outputs]
    for (path, rows), definition in zip(outputs, definitions, strict=True):
        path.touch(exist_ok=False)
        write_meta(_meta_path(path), definition, exclusive=True)
        for record in rows:
            append_record(path, record)
    n_all_contracts = len(contracts["fit"] | contracts["eval"])
    print(f"拆分 {run_path}：{len(records)} 条 · {n_all_contracts} 份合同（两组合同互斥）")
    print(f"拟合组 {fit_id}：{len(groups['fit'])} 条 · {len(contracts['fit'])} 份合同")
    print(f"评估组 {eval_id}：{len(groups['eval'])} 条 · {len(contracts['eval'])} 份合同")
    print(f"输出 {fit_path} 与 {eval_path}")
    return fit_path, eval_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="按合同哈希把运行拆成拟合/评估两组（合同互斥），不覆盖原件"
    )
    parser.add_argument("run", type=Path, help="既有运行的 JSONL 路径（同名 .meta.json 需存在）")
    parser.add_argument("fit_id", help="拟合组 run_id，输出 <fit_id>.jsonl 与同名 meta")
    parser.add_argument("eval_id", help="评估组 run_id，输出 <eval_id>.jsonl 与同名 meta")
    args = parser.parse_args()
    split(args.run, args.fit_id, args.eval_id)


if __name__ == "__main__":
    main()
