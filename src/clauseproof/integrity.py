"""实验身份、记录归属及完整性。只使用公开配置摘要，不读取凭据。"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path

from clauseproof import judge, route, storage
from clauseproof.models import ClauseKey, Query, Record, RunMeta, Status


def digest(value: object) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


def identify(
    meta: RunMeta, queries: Sequence[Query], thresholds: Mapping[ClauseKey, float]
) -> RunMeta:
    if not meta.run_id.strip() or Path(meta.run_id).name != meta.run_id:
        raise ValueError("非法 run_id")
    if (
        not queries
        or len(queries) != meta.n_queries
        or len({q.query_id for q in queries}) != len(queries)
    ):
        raise ValueError("查询为空、重复或与 n_queries 不符")
    if len({q.contract_id for q in queries}) != meta.n_contracts:
        raise ValueError("合同数量与 n_contracts 不符")
    if any(not 0 <= thresholds[c] <= 1 for c in ClauseKey):
        raise ValueError("阈值超出范围")
    if any(
        x is not None for x in (meta.parent_run_id, meta.subset_digest, meta.origin_fingerprint)
    ):
        raise ValueError("派生数据只读")
    meta = replace(meta, policy=route.POLICY_VERSION, fingerprint=None)
    fields = asdict(meta)
    del fields["started_at"], fields["origin_fingerprint"]
    fields["thresholds"] = {c.name: float(thresholds[c]) for c in ClauseKey}
    fields["queries"] = {
        q.query_id: digest((q.contract_text, judge.build_prompt(q))) for q in queries
    }
    return replace(meta, fingerprint=digest(fields))


def check_rows(rows: Sequence[Record], meta: RunMeta, run_id: str) -> None:
    if not rows or len({r.query_id for r in rows}) != len(rows):
        raise ValueError("记录为空或 query_id 重复")
    if meta.parent_run_id is None:
        if meta.origin_fingerprint is not None:
            raise ValueError("原始运行不应声明派生来源指纹")
        if meta.policy is not None and meta.fingerprint is None:
            raise ValueError("新版原始运行缺少指纹")
        expected = meta.fingerprint
    else:
        if meta.fingerprint is not None:
            raise ValueError("派生数据不能声明可恢复的运行指纹")
        expected = meta.origin_fingerprint
    # 旧版历史仅在元数据与每一条记录均无指纹时兼容。
    for r in rows:
        if r.run_fingerprint != expected:
            raise ValueError("记录运行指纹与声明的原始运行不一致")
        if (r.run_id, r.model, r.commit) != (run_id, meta.model, meta.commit):
            raise ValueError("记录与运行 run_id/model/commit 不一致")
        if r.query_id != f"{r.contract_id}::{r.clause.name}":
            raise ValueError("记录合同或条款与 query_id 不一致")


def resume_ids(path: Path, meta_path: Path, meta: RunMeta, queries: Sequence[Query]) -> set[str]:
    if not (path.is_file() and meta_path.is_file()):
        raise ValueError("恢复需要成对的 JSONL 和 meta")
    old = storage.read_meta(meta_path)
    if not old.fingerprint:
        raise ValueError("旧版或派生运行缺少身份指纹，只可报告，不可恢复")
    if old != replace(meta, started_at=old.started_at) or old.commit == "unknown":
        raise ValueError("运行身份不兼容或 commit 未知，拒绝恢复")
    if not path.read_bytes().endswith(b"\n"):
        raise ValueError("空文件或不完整 JSONL 尾行")
    rows = list(storage.read_records(path))
    check_rows(rows, old, old.run_id)
    index = {q.query_id: q for q in queries}
    for r in rows:
        q = index.get(r.query_id)
        if q is None:
            raise ValueError("未知历史查询")
        if r.status is Status.OK and r.prompt_hash != judge._prompt_hash(*judge.build_prompt(q)):
            raise ValueError("历史记录提示摘要不一致")
    return {r.query_id for r in rows}


def is_fit(contract_id: str) -> bool:
    return sha256(contract_id.encode()).digest()[-1] % 2 == 0


def derived(meta: RunMeta, run_id: str, rows: Sequence[Record]) -> RunMeta:
    if not rows:
        raise ValueError("派生组为空")
    return replace(
        meta,
        run_id=run_id,
        parent_run_id=meta.parent_run_id or rows[0].run_id,
        fingerprint=None,
        origin_fingerprint=meta.origin_fingerprint
        if meta.parent_run_id is not None
        else meta.fingerprint,
        subset_digest=digest(sorted(r.query_id for r in rows)),
        actual_queries=len(rows),
        actual_contracts=len({r.contract_id for r in rows}),
    )


def validate_sample(meta: RunMeta, rows: Sequence[Record], pool: set[str]) -> str:
    """pool 是原采样池的全部 gold 键。旧 M4 仅接受完整可重建的哈希分组。"""
    if len(pool) != meta.n_queries or len({q.rsplit("::", 1)[0] for q in pool}) != meta.n_contracts:
        raise ValueError("gold 采样池与 meta 不符")
    actual = {r.query_id for r in rows}
    if not actual <= pool:
        raise ValueError("记录缺少 gold")
    expected = pool
    origin = meta.run_id
    if meta.parent_run_id is not None:
        origin = meta.parent_run_id
        if not origin or derived(meta, meta.run_id, rows) != meta:
            raise ValueError("partial: 派生组数量或查询摘要不匹配")
        expected = actual
    elif any(
        x is not None for x in (meta.subset_digest, meta.actual_queries, meta.actual_contracts)
    ):
        raise ValueError("缺少派生来源")
    elif meta.fingerprint is None and meta.run_id in ("m1-fit", "m1-eval") and actual != pool:
        origin = "m1-baseline-dev"
        expected = {q for q in pool if is_fit(q.rsplit("::", 1)[0]) == (meta.run_id == "m1-fit")}
    check_rows(rows, meta, origin)
    if actual != expected:
        raise ValueError("partial: 未完成运行，拒绝正式报告")
    return "subset" if actual != pool else "complete"
