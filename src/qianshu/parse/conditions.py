"""适用条件（明道云「适用条件」子表）只能人工配置：识别到就整条待核。"""

from dataclasses import replace

from .evidence import EvidenceReview, issue
from .protocol import FieldResult, Policy, StatementStatus

# 高特异度短语：只收明确指向「适用条件」配置项的写法。单独的「罚停」「在线」不在其列，
# 「罚停 N 个月用户」「在线用户」描述的是人群，不拦。
CONDITION_PHRASES = (
    "当天罚停", "罚停开通", "仅限在线", "在线状态", "指定渠道充值", "充值渠道", "接入规格",
)
CONDITION_REASON = "含适用条件：需人工配置"
_UNSETTLED = {StatementStatus.AMBIGUOUS, StatementStatus.CONFLICT, StatementStatus.CONDITIONAL}


def _policy_text(policy: Policy, review: EvidenceReview, results: dict[str, FieldResult]) -> str:
    parts = []
    for span in (policy.main, *policy.continuations):
        corrected = review.corrected_span(span) or span
        block = review.sources.blocks.get(corrected.source_id)
        if block is not None and 0 <= corrected.start < corrected.end <= len(block.text):
            parts.append(block.text[corrected.start:corrected.end])
    parts.extend(quote.text for quote in results["user_scope"].evidence)
    return "\n".join(parts)


def matched_phrases(text: str) -> list[str]:
    compact = "".join(text.split())
    return [phrase for phrase in CONDITION_PHRASES if phrase in compact]


def check_conditions(results: dict[str, FieldResult], policy: Policy, review: EvidenceReview) -> list[str]:
    """命中时把「适用用户范围」判待核，并返回一条提醒。"""
    hits = matched_phrases(_policy_text(policy, review, results))
    reported = results.get("applicable_conditions")
    statement = reported.statement if reported is not None else None
    if statement is not None and statement.status is StatementStatus.CERTAIN and statement.value:
        hits.extend(item.strip() for item in statement.value if isinstance(item, str) and item.strip())
    elif statement is not None and statement.status in _UNSETTLED:
        hits.append("适用条件表述待定")
    hits = list(dict.fromkeys(hits))
    if not hits:
        return []
    reason = f"{CONDITION_REASON}（命中：{'、'.join(hits)}）"
    results["user_scope"] = replace(issue(results["user_scope"], "applicable_conditions"), detail=reason)
    return [reason]
