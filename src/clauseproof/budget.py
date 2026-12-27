"""固定批次人工名额分配。只消费业务记录、预算及已拟合模型。"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256

from clauseproof import route
from clauseproof.models import ClauseKey, Presence, Record, Route, Status
from clauseproof.risk import RiskModel


class Strategy(StrEnum):
    RANDOM = "RANDOM"
    CONFIDENCE = "CONFIDENCE"
    SMOOTHED_RISK = "SMOOTHED_RISK"


@dataclass(frozen=True, slots=True)
class ReviewBudget:
    max_reviews: int | None = None
    review_rate: float | Decimal | None = None

    def limit(self, n: int) -> int:
        if n <= 0:
            raise ValueError("批次不能为空")
        if (self.max_reviews is None) == (self.review_rate is None):
            raise ValueError("必须且只能指定 --max-reviews 或 --review-rate")
        if self.max_reviews is not None:
            if type(self.max_reviews) is not int or not 0 <= self.max_reviews <= n:
                raise ValueError("max_reviews 必须是 0 到批次大小之间的整数")
            return self.max_reviews
        if type(self.review_rate) not in (float, int, Decimal):
            raise ValueError("review_rate 必须为数值")
        rate = Decimal(str(self.review_rate))
        if not rate.is_finite() or not 0 <= rate <= 1:
            raise ValueError("review_rate 必须在 [0,1] 内且有限")
        # 精确计算十进制输入的 floor，避免乘法受浮点或 Decimal 上下文舍入。
        if rate.is_zero() or rate.adjusted() < -len(str(n)):
            return 0
        numerator, denominator = rate.as_integer_ratio()
        return n * numerator // denominator


@dataclass(frozen=True, slots=True)
class ReviewTask:
    query_id: str
    reason: str
    confidence: float | None = None
    risk: float | None = None


@dataclass(frozen=True, slots=True)
class ReviewPlan:
    total: int
    budget: int
    mandatory: tuple[ReviewTask, ...]
    extra: tuple[ReviewTask, ...]
    auto_ids: tuple[str, ...] | None

    @property
    def shortfall(self) -> int:
        return max(0, len(self.mandatory) - self.budget)

    @property
    def reason(self) -> str | None:
        return "强制复核需求超过预算，禁止执行" if self.shortfall else None

    @property
    def status(self) -> str:
        return "BUDGET_INFEASIBLE" if self.shortfall else "FEASIBLE"


def anonymous_id(query_id: str) -> str:
    return sha256(query_id.encode()).hexdigest()


def _priority(r: Record, strategy: Strategy, seed: int, model: RiskModel | None) -> tuple:
    # 二次摘要允许仅持有匿名任务 ID 的审查者独立复算所有种子的顺序。
    token = anonymous_id(r.query_id)
    tie = sha256(f"{seed}:{token}".encode()).digest()
    confidence = r.judgment.confidence
    if strategy is Strategy.RANDOM:
        return (tie, token)
    if strategy is Strategy.CONFIDENCE:
        return (confidence, tie, token)
    return (-model.score(r.clause, confidence), confidence, tie, token)


def _validate(records: Sequence[Record]) -> None:
    seen = set()
    for r in records:
        if (
            not isinstance(r, Record)
            or not isinstance(r.clause, ClauseKey)
            or not isinstance(r.status, Status)
        ):
            raise ValueError("非法 Record")
        if (
            not isinstance(r.contract_id, str)
            or not r.contract_id.strip()
            or r.query_id != f"{r.contract_id}::{r.clause.name}"
            or r.query_id in seen
        ):
            raise ValueError("查询身份错误或 query_id 重复")
        seen.add(r.query_id)
        if r.status is Status.OK:
            j = r.judgment
            if (
                not isinstance(j.present, Presence)
                or not isinstance(r.route, Route)
                or type(j.confidence) not in (int, float)
                or any(not isinstance(s.quote, str) or type(s.valid) is not bool for s in r.spans)
                or tuple(s.quote for s in r.spans) != j.quotes
            ):
                raise ValueError("记录的判定或引用不一致")


def plan_review(
    records: Sequence[Record],
    budget: ReviewBudget,
    *,
    strategy: Strategy = Strategy.CONFIDENCE,
    seed: int = 42,
    model: RiskModel | None = None,
) -> ReviewPlan:
    limit = budget.limit(len(records))
    _validate(records)
    strategy = Strategy(strategy)
    if type(seed) is not int:
        raise ValueError("seed 必须为整数")
    if strategy is Strategy.SMOOTHED_RISK:
        if model is None:
            raise ValueError("SMOOTHED_RISK 需要拟合来源 --fit")
        if any(r.contract_id in model.training_contracts for r in records):
            raise ValueError("拟合与评估合同重叠")
    elif model is not None:
        raise ValueError("仅 SMOOTHED_RISK 接受拟合模型")
    mandatory = []
    candidates = []
    for r in records:
        replay = route.replay(r, 0)
        if replay.route is Route.AUTO_PASS:
            candidates.append(r)
        else:
            reason = r.status.value if r.status is not Status.OK else replay.review_reason
            mandatory.append(ReviewTask(r.query_id, reason))
    required = tuple(sorted(mandatory, key=lambda task: task.query_id))
    k = limit - len(required)
    if k < 0:
        return ReviewPlan(len(records), limit, required, (), None)
    ordered = sorted(candidates, key=lambda r: _priority(r, strategy, seed, model))
    extra = tuple(
        ReviewTask(
            r.query_id,
            strategy.value,
            r.judgment.confidence,
            float(model.score(r.clause, r.judgment.confidence)) if model else None,
        )
        for r in ordered[:k]
    )
    return ReviewPlan(len(records), limit, required, extra, tuple(r.query_id for r in ordered[k:]))
