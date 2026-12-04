"""把现有 pipeline 的解析入口接成 ParserPort（#221 §0「复用」）。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from ..feishu.entrance import Application
from .ports import Parsed

PipelineFactory = Callable[[Callable[..., None], date], Callable[[Application], Any]]


class PipelineParser:
    """make_pipeline(on_review, today) 返回 qianshu.pipeline.Pipeline 实例（由 S-1-4 装配模型与规则），
    today 须作为 Pipeline(today=lambda: today) 传入，使解析与校验以本次的「今天」为基准（G622）。

    Pipeline 只在解析成功时回调 on_review(drafts, policies, requires_full_review)；
    没回调即解析不完整。drafts 交给 plan 的是 pipeline 的政策对象（含 draft 与 validation）。
    """

    def __init__(self, make_pipeline: PipelineFactory) -> None:
        self._make = make_pipeline

    def parse(self, text: str, today: date) -> Parsed:
        captured: list[tuple] = []
        pipeline = self._make(lambda drafts, policies, full: captured.append((drafts, policies, full)), today)
        try:
            pipeline(Application(None, text, ()))
        except Exception:
            return Parsed((), failure="解析异常")
        if not captured:
            return Parsed((), failure="解析不完整")
        drafts, policies, full_review = captured[0]
        if not policies:
            return Parsed((), failure="没有解析出政策")
        hints: tuple[str, ...] = ()
        if full_review:
            # 0.6.4（G684）：模型报结构问题不再整封拦下（结果不稳定）。照常进入可建判定，提示写进每条「自动调整」。
            hints = (structure_hint(drafts),)
            policies = _validated(policies, today)
        return Parsed(tuple(policies), country=_country(drafts), original_dates=_original_dates(drafts, policies),
                      hints=hints)


def structure_hint(drafts: Any) -> str:
    """只写结构问题码与计数，不写原文。"""
    codes = [str(getattr(issue, "code", "")) for issue in getattr(drafts, "structure_issues", ()) or ()]
    codes = [code for code in codes if code]
    if not codes:
        return "解析提示：结构存疑，请人工提交前核对"
    shown = "、".join(f"{code}×{codes.count(code)}" for code in dict.fromkeys(codes))
    return f"解析提示：结构存疑（码 {shown}），请人工提交前核对"


def _validated(policies: Any, today: date) -> list[Any]:
    """pipeline 在需人工核对全文时不跑校验；060 主路补跑一次（与装配同口径：R8 交明道云侧）。"""
    from dataclasses import replace

    from .. import validate

    pending = [p for p in policies if getattr(p, "validation", None) is None and hasattr(p, "draft")]
    if not pending:
        return list(policies)
    try:
        facts = validate.ValidationFacts(tag_end_checked_downstream=True)
        results = validate.validate_batch([(p.draft, facts) for p in policies], today=today)
        return [replace(p, draft=d, validation=r) for p, (d, r) in zip(policies, results, strict=True)]
    except Exception:
        return list(policies)


def _country(drafts: Any) -> str | None:
    values = set()
    for draft in drafts or ():
        result = getattr(draft, "field_results", {}).get("country")
        value = getattr(result, "value", None)
        if not isinstance(value, str) or not value or getattr(result, "needs_confirmation", False):
            return None
        values.add(value)
    return values.pop() if len(values) == 1 else None


def _value(draft: Any, name: str) -> str | None:
    value = getattr(getattr(draft, name, None), "value", None)
    return value if isinstance(value, str) else None


def _original_dates(drafts: Any, policies: Any) -> tuple[tuple[str | None, str | None], ...]:
    """解析草稿（未经 _review_mutex 与 R1 改写）与 policies 一一对应；数量不符时不给，plan 应拒绝平移。"""
    drafts = list(drafts or ())
    if len(drafts) != len(policies):
        return ()
    return tuple((_value(draft, "start_date"), _value(draft, "end_date")) for draft in drafts)
