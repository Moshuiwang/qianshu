"""适用条件（明道云「适用条件」子表）只能人工配置：识别到就整条待核。"""

from collections.abc import Sequence
from dataclasses import replace

from .evidence import EvidenceReview, issue
from .protocol import FieldResult, Policy, StatementStatus

# 高特异度短语：只收明确指向「适用条件」配置项的写法。单独的「罚停」「在线」不在其列，
# 「罚停 N 个月用户」「在线用户」描述的是人群，不拦。
CONDITION_PHRASES = (
    "当天罚停", "罚停开通", "仅限在线", "在线状态", "指定渠道充值", "充值渠道", "接入规格",
)
CONDITION_REASON = "含适用条件：需人工配置"
MODEL_REPORTED = "模型另报适用条件，请看原文引文"
UNSETTLED = "适用条件表述待定"
SHARED = "批内共享段落命中：{hits}，无法归属到具体政策"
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


def policy_body(policy: Policy, review: EvidenceReview) -> str:
    """本条主段与续段原文。"""
    parts = []
    for span in (policy.main, *policy.continuations):
        corrected = review.corrected_span(span) or span
        block = review.sources.blocks.get(corrected.source_id)
        if block is not None and 0 <= corrected.start < corrected.end <= len(block.text):
            parts.append(block.text[corrected.start:corrected.end])
    return "\n".join(parts)


def matched_phrases(text: str) -> list[str]:
    compact = "".join(text.split())
    return [phrase for phrase in CONDITION_PHRASES if phrase in compact]


def shared_hits(policies: Sequence[Policy], review: EvidenceReview) -> list[str]:
    """批前言、共享段落等不在任何政策范围内的正文：命中短语时无法归属到具体政策。"""
    covered: dict[str, list[tuple[int, int]]] = {}
    for policy in policies:
        for span in (policy.main, *policy.continuations):
            corrected = review.corrected_span(span) or span
            covered.setdefault(corrected.source_id, []).append((corrected.start, corrected.end))
    hits: list[str] = []
    for block_id, block in review.sources.blocks.items():
        text = list(block.text)
        for start, end in covered.get(block_id, ()):
            for index in range(max(start, 0), min(end, len(text))):
                text[index] = "\0"
        # 只在政策范围处断开；换行和空白在 matched_phrases 里去掉后再匹配（收敛轮 6）。
        for piece in "".join(text).split("\0"):
            hits.extend(matched_phrases(piece))
    return list(dict.fromkeys(hits))


def check_conditions(results: dict[str, FieldResult], policy: Policy, review: EvidenceReview,
                     batch_hits: Sequence[str] = ()) -> list[str]:
    """命中时把「适用用户范围」判待核，并返回一条提醒。

    原因与提醒只用固定文案和本模块的固定短语；模型报的条件原文不进原因与提醒（#221 审核修复 9），
    人工在卡片的原文引文里查看（引文走卡片既有脱敏）。
    """
    hits = matched_phrases(_policy_text(policy, review, results))
    notes: list[str] = []
    reported = results.get("applicable_conditions")
    statement = reported.statement if reported is not None else None
    explicit = "applicable_conditions" in policy.fields.model_fields_set
    if statement is not None and statement.status is StatementStatus.CERTAIN and statement.value:
        if any(isinstance(item, str) and item.strip() for item in statement.value):
            notes.append(MODEL_REPORTED)
    elif statement is not None and (statement.status in _UNSETTLED
                                    or (explicit and statement.status is StatementStatus.UNSUPPORTED)):
        # 显式报「缺证据」同样待核；字段缺失按历史兼容不拦。
        notes.append(UNSETTLED)
    if batch_hits:
        notes.append(SHARED.format(hits="、".join(batch_hits)))
    hits = list(dict.fromkeys(hits))
    if not hits and not notes:
        return []
    detail = "；".join([*([f"命中：{'、'.join(hits)}"] if hits else []), *notes])
    reason = f"{CONDITION_REASON}（{detail}）"
    results["user_scope"] = replace(issue(results["user_scope"], "applicable_conditions"), detail=reason)
    return [reason]
