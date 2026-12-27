"""固定分箱和先验强度。模型只接收条款、置信度，不持有评估标签。"""

from bisect import bisect_right
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from types import MappingProxyType

from clauseproof import metrics, route
from clauseproof.models import ClauseKey, GoldLabel, Presence, Record, Route

CUTS = (0.80, 0.90, 0.95)
ALPHA = 10
type Group = tuple[ClauseKey, int]


def group(clause: ClauseKey, confidence: float) -> Group:
    if not 0 <= confidence <= 1:
        raise ValueError("置信度超出 [0,1]")
    return clause, bisect_right(CUTS, confidence)


@dataclass(frozen=True, slots=True)
class RiskModel:
    prior: Fraction
    scores: Mapping[Group, Fraction]
    training_contracts: frozenset[str]

    def score(self, clause: ClauseKey, confidence: float) -> Fraction:
        return self.scores.get(group(clause, confidence), self.prior)


def fit(records: Sequence[Record], gold: Mapping[str, GoldLabel]) -> RiskModel:
    """只使用拟合组可选项。分数以有理数计算，避免等风险比较受舍入影响。"""
    metrics.validate(records, gold)
    counts: Counter[Group] = Counter()
    errors: Counter[Group] = Counter()
    for r in records:
        if route.replay(r, 0).route is not Route.AUTO_PASS:
            continue
        key = group(r.clause, r.judgment.confidence)
        counts[key] += 1
        if gold[r.query_id].has_answer != (r.judgment.present is Presence.PRESENT):
            errors[key] += 1
    if not counts:
        raise ValueError("拟合组没有非强制候选，无法估计风险")
    prior = Fraction(errors.total(), counts.total())
    scores = {k: (errors[k] + ALPHA * prior) / (n + ALPHA) for k, n in counts.items()}
    return RiskModel(prior, MappingProxyType(scores), frozenset(r.contract_id for r in records))
