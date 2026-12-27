"""路由决策：按置信度阈值决定自动通过或转人工，以及各类别阈值的自动选择。

契约见 docs/design/0003-interfaces.md §3、tasks/T-005.md、tasks/T-008.md。
纯函数模块：无 IO，不 import llm / storage / runner / metrics。
统一策略 decide 同时处理证据、降级与阈值。

select_thresholds 的确定性贪心（0003 §3 要求在此写明）：
- target_review_rate 是上界而非目标值：算法在「再升一档也不能减少错误」时停止，
  不为凑满复核率把判对的条目推给人工，因此实际复核率常低于目标值（T-013）
- 候选阈值：每类别 = 该类别非强制复核记录实际出现过的 confidence 值（去重升序）∪ {0.0, 1.0}。
  1.0 仅为候选完备性保留（无害），target=1.0 不承诺全量转人工——无收益即停；
  confidence 恰为 1.0 的记录仍会因 >= 语义自动通过（0003 §3 已知边界）
- 初始全部类别阈值为 0.0（尽可能自动）；证据不足、UNCERTAIN 与失败记录必然转人工，
  故起始复核率即不可约复核率，target 低于它时抛 ValueError
- 每轮对每个类别取「下一档」= 候选中略大于当前阈值、且能减少错误的最小值：
  空档（不使任何记录改判）与零收益档（只翻出判对记录）都被跳过——
  升到这些档位不减少任何错误；收益比 = 该档新增转人工记录中的错误数 /
  新增转人工数，取收益比最大的类别提升一档，并列按 ClauseKey 定义顺序取第一个
- 所有类别都不存在能减少错误的档位时停止（「再升一档也不能减少错误」）：
  继续升档只会把判对的条目推给人工、拉低自动通过准确率却不减少错误
  （T-013 修复的零收益提升）；target=1.0 也停在此无收益停止点，不承诺全量转人工
- 只在拟合预算内比较候选。下一个档位已超预算时跳过该类别。
- 「判定正确」口径与 metrics 相同（gold.has_answer 与 present 是否 PRESENT 一致），
  按任务书要求复制该纯函数，不 import metrics 以避免循环依赖

sweep 对每个目标复核率调 select_thresholds 并按 replay 重算路由统计，
任一目标不可满足时整体抛 ValueError（消息含该目标与下界），不跳过、不截断。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from clauseproof.models import (
    ClauseKey,
    GoldLabel,
    Judgment,
    Presence,
    Record,
    Route,
    Span,
    Status,
)

POLICY_VERSION = "cp-r01-v1"
DEFAULT_THRESHOLD = 0.8


def decide(
    judgment: Judgment, spans: Sequence[Span], threshold: float
) -> tuple[Judgment, Route, str | None]:
    """单条、批量、曲线与派生数据共用，保留定位证据及强制原因。"""
    result = apply_route(judgment, threshold)
    if judgment.present is Presence.UNCERTAIN:
        if judgment.quotes and not any(q.strip() for q in judgment.quotes):
            return judgment, Route.TO_HUMAN, "all_invalid"
        return judgment, Route.TO_HUMAN, "uncertain"
    if judgment.present is Presence.PRESENT:
        valid = sum(s.valid and bool(s.quote.strip()) for s in spans)
        if not valid:
            return replace(judgment, present=Presence.UNCERTAIN), Route.TO_HUMAN, "all_invalid"
        if valid != len(judgment.quotes):
            return judgment, Route.TO_HUMAN, "mixed_invalid"
    return judgment, result, "low_confidence" if result is Route.TO_HUMAN else None


def replay(record: Record, threshold: float) -> Record:
    if record.status is not Status.OK:
        return record
    spans = tuple(
        s if s.quote.strip() or not s.valid else Span(s.quote, None, None, False, 0, "none")
        for s in record.spans
    )
    judgment, result, reason = decide(record.judgment, spans, threshold)
    if record.review_reason == "all_invalid" and reason == "uncertain":
        reason = record.review_reason
    return replace(record, judgment=judgment, spans=spans, route=result, review_reason=reason)


def apply_route(judgment: Judgment, threshold: float) -> Route:
    """仅计算置信度门槛。业务路由必须经 decide 检查证据。"""
    if not 0.0 <= threshold <= 1.0:
        raise ValueError(
            f"route: threshold 违反 0.0<=threshold<=1.0，期望 [0.0, 1.0]，实际 {threshold!r}"
        )
    if judgment.present is Presence.UNCERTAIN:
        return Route.TO_HUMAN
    if judgment.confidence >= threshold:
        return Route.AUTO_PASS
    return Route.TO_HUMAN


@dataclass(frozen=True, slots=True)
class RoutingPoint:
    """复核率–准确率曲线上的一个采样点（0003 §3，由 sweep 构造）。"""

    target_review_rate: float
    actual_review_rate: float
    auto_pass_accuracy: float | None  # 自动通过条目中判对的比例；无自动通过条目时 None
    post_review_accuracy: float  # 1 − 自动通过且错误数 / 全部条目数
    thresholds: dict[ClauseKey, float]
    n_human: int
    n_auto: int
    n_auto_wrong: int


def select_thresholds(
    records: Sequence[Record],
    gold: Mapping[str, GoldLabel],
    *,
    target_review_rate: float,
) -> dict[ClauseKey, float]:
    """在整体复核率 ≤ target_review_rate 的前提下确定性地选各类别阈值（算法见模块 docstring）。

    target_review_rate 是上界而非目标值：算法在「再升一档也不能减少错误」时停止，
    不为凑满复核率把判对的条目推给人工，因此实际复核率常低于目标值。
    返回恰好 6 个键（全部 ClauseKey），值为该类别候选集中的元素；
    同一输入两次调用返回完全相同的字典。
    """
    if not 0.0 < target_review_rate <= 1.0:
        raise ValueError(
            "route: target_review_rate 违反 0.0<target_review_rate<=1.0，"
            f"期望 (0.0, 1.0]，实际 {target_review_rate!r}"
        )
    n_total = len(records)
    eligible = _decided(records)
    human_count = n_total - len(eligible)
    if n_total and target_review_rate < human_count / n_total:
        raise ValueError(
            "route: target_review_rate 违反 >= 不可约复核率（证据不足、UNCERTAIN 与失败记录占比），"
            f"期望 >= {human_count / n_total!r}，实际 {target_review_rate!r}"
        )
    grouped: dict[ClauseKey, list[Record]] = {clause: [] for clause in ClauseKey}
    for record in eligible:
        grouped[record.clause].append(record)
    candidates = {clause: _candidates(group) for clause, group in grouped.items()}
    thresholds: dict[ClauseKey, float] = {clause: 0.0 for clause in ClauseKey}
    # 用相同比率比较修正乘法舍入，避免把恰好可用的一条预算截掉。
    budget = int(target_review_rate * n_total)
    if n_total and (budget + 1) / n_total <= target_review_rate:
        budget += 1
    if n_total and budget / n_total > target_review_rate:
        budget -= 1
    while True:
        best = _best_raise(
            candidates,
            grouped,
            thresholds,
            gold,
            budget - human_count,
        )
        if best is None:
            break  # 无收益停止点：任何类别再升一档也不能减少错误
        clause, next_value, added = best
        thresholds[clause] = next_value
        human_count += added
    return thresholds


def sweep(
    records: Sequence[Record],
    gold: Mapping[str, GoldLabel],
    *,
    review_rates: Sequence[float],
) -> tuple[RoutingPoint, ...]:
    """对每个目标复核率选阈值并计算曲线点，顺序与 review_rates 一致（算法见模块 docstring）。

    任一目标低于不可约复核率时整体抛 ValueError（select_thresholds 的消息
    已含该目标与下界），不跳过该点、不截断结果。
    """
    return tuple(
        point_on(records, gold, select_thresholds(records, gold, target_review_rate=rate), rate)
        for rate in review_rates
    )


def point_on(
    records: Sequence[Record],
    gold: Mapping[str, GoldLabel],
    thresholds: Mapping[ClauseKey, float],
    target_review_rate: float,
) -> RoutingPoint:
    return summarize(
        [replay(r, thresholds[r.clause]) for r in records], gold, thresholds, target_review_rate
    )


def summarize(
    records: Sequence[Record],
    gold: Mapping[str, GoldLabel],
    thresholds: Mapping[ClauseKey, float],
    target_review_rate: float,
) -> RoutingPoint:
    """按传入记录的现有路由统计，失败计人工。"""
    auto = [r for r in records if r.route is Route.AUTO_PASS]
    n = len(records)
    wrong = sum(not _is_correct(r, gold) for r in auto)
    return RoutingPoint(
        target_review_rate,
        (n - len(auto)) / n if n else 0,
        (len(auto) - wrong) / len(auto) if auto else None,
        1 - wrong / n if n else 1,
        dict(thresholds),
        n - len(auto),
        len(auto),
        wrong,
    )


def _candidates(clause_records: Sequence[Record]) -> list[float]:
    """候选阈值 = 该类别非强制复核记录实际出现过的 confidence 值（去重升序）∪ {0.0, 1.0}。

    1.0 仅为候选完备性保留（无害），target=1.0 不承诺全量转人工——无收益即停（T-013）；
    confidence 恰为 1.0 的记录仍会因 >= 语义自动通过（0003 §3 已知边界）。
    """
    values = {record.judgment.confidence for record in clause_records if record.status is Status.OK}
    return sorted(values | {0.0, 1.0})


def _decided(clause_records: Sequence[Record]) -> list[Record]:
    """该类别中会随阈值改判的记录：阈值为零时可自动通过。"""
    return [record for record in clause_records if replay(record, 0).route is Route.AUTO_PASS]


def _is_correct(record: Record, gold: Mapping[str, GoldLabel]) -> bool:
    """判定正确 = gold.has_answer 与 present（PRESENT/ABSENT）一致（同 metrics 口径）。"""
    return gold[record.query_id].has_answer == (record.judgment.present is Presence.PRESENT)


def _best_raise(
    candidates: Mapping[ClauseKey, list[float]],
    decided: Mapping[ClauseKey, list[Record]],
    thresholds: Mapping[ClauseKey, float],
    gold: Mapping[str, GoldLabel],
    remaining: int,
) -> tuple[ClauseKey, float, int] | None:
    """收益比（减少错误数 / 增加复核数）最大的下一档提升。

    「下一档」= 候选中略大于当前阈值、且能减少错误的最小值：空档（不使任何
    判定记录改判，如 UNCERTAIN 记录的 confidence 档位）与零收益档（只翻出
    判对记录）都被跳过，因为升到这些档位不减少任何错误；零收益档之后的
    更高档位可能翻出错档之后的判错记录，故跳过而非终止。
    返回 (类别, 下一档阈值, 新增转人工数)；任何类别都无可减少错误的档位时 None。
    并列按 ClauseKey 定义顺序取第一个（仅严格更大才替换）。
    新增转人工沿用 apply_route 规则：confidence 落在 [当前阈值, 下一档) 的判定记录改判。
    """
    best: tuple[ClauseKey, float, int] | None = None
    best_ratio = -1.0
    for clause in ClauseKey:
        current = thresholds[clause]
        for value in candidates[clause]:
            if value <= current:
                continue
            flipped = [
                record
                for record in decided[clause]
                if current <= record.judgment.confidence < value
            ]
            if len(flipped) > remaining:
                break
            if not flipped:
                continue
            errors = sum(1 for record in flipped if not _is_correct(record, gold))
            if errors == 0:
                continue
            added = len(flipped)
            ratio = errors / added
            if ratio > best_ratio:
                best = (clause, value, added)
                best_ratio = ratio
            break  # 该类别只取最小的能减少错误的档位，更高档留给后续轮次
    return best
