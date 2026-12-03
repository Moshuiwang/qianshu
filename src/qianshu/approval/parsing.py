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
        if full_review:
            return Parsed(tuple(policies), failure="需人工核对全文")
        if not policies:
            return Parsed((), failure="没有解析出政策")
        return Parsed(tuple(policies), country=_country(drafts), original_dates=_original_dates(drafts, policies))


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
