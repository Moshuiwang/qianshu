"""演练 P0 防护（0.8.0，Trace #259 S-1-6；产品文档 6.4 F4.1e）：三类「会建错正式单」的情形一律不建、转人工。

080 只读演练把会建条目与人工实际配置逐字段比对，判出三类 P0。口径「宁可不建」：只拦不改，不自动展开节目包、
不改写充值档与天数（展开范围属产品取舍）。判定全部是确定规则（不调用模型），只作用于本来会建的条目，
其余条目原样返回。

1. 多包适用：本条原文（本条主段 + 不属于任何一条的共享段落）写明「其他包 / 所有包也享受」等，
   节目包只按申请所列行建会漏行 → 不建。
2. 多档充值：本条原文写出两档及以上不同的「充 N 送 M」（如月档与周档并存），草稿只能建一档 → 不建。
3. 补全天数不一致：同一申请里同优惠类型、另一天数相同的条目，充值 / 赠送天数取值不一致，
   且其中有模型补全的取值 → 这些模型补全的条目都不建（无法证明哪一条对）。

原因文字是固定文案，不带申请原文；群汇报归入「需人工确认取值」。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from .ports import Parsed, Plan, PlanItem, SIDE_PARSE

_LOG = logging.getLogger(__name__)
OTHER_PACKAGES = "申请写明其他包也适用，节目包范围需人工确认"
MULTI_TIER = "申请写明多档充值赠送，本条只建一档，充值档位需人工确认"
FILL_MISMATCH = "补全的{label}与同一申请同类条目不一致，需人工确认"
CODE_OTHER_PACKAGES = "other_packages_apply"
CODE_MULTI_TIER = "multi_recharge_tier"
CODE_FILL_MISMATCH = "fill_days_mismatch"
MODEL_SOURCE = "模型补全"
DAY_FIELDS = (("recharge_days", "gift_days", "充值天数"), ("gift_days", "recharge_days", "赠送天数"))

# ---- 1. 多包适用 ----
_PACKAGE_WORD = r"(?:节目|产品)?(?:包|套餐)"
_OTHER_PACKAGE = re.compile(r"(?:其他|其它|别的|所有|全部|任意|任何)(?:的)?" + _PACKAGE_WORD)
_ANY_PACKAGE = re.compile(r"不限(?:定)?" + _PACKAGE_WORD + r"|全包(?:适用|通用|享受)")
_ENJOY = re.compile(r"享|适用|参加|参与|有效|可以|均可|通用")
_NEGATED = re.compile(r"不享|不适用|不参|无效|不可|不能|除外|不包括|不含|不在|无法")
_EN_OTHER_PACKAGE = re.compile(r"\b(?:other|all|any)\s+(?:the\s+)?(?:bouquets?|packages?)\b", re.IGNORECASE)
_EN_NEGATED = re.compile(r"\b(?:not|excluded?|except)\b", re.IGNORECASE)
_WINDOW = 16

# ---- 2. 多档充值 ----
_NUM = r"(\d+|[一二两三四五六七八九十]+|半)"
_UNIT = r"(?:个)?\s*(月|周|星期|礼拜|天|日|年)"
_TIER = re.compile(r"(?:充值|充|购买|买)\s*" + _NUM + r"\s*" + _UNIT + r"[^\n。；;充买]{0,12}?(?:赠送|赠|送)\s*"
                   + _NUM + r"\s*" + _UNIT)
_EN_UNIT = r"(months?|weeks?|days?)"
_EN_TIER = re.compile(r"\b(?:recharge|pay|buy|subscribe)\s+(\d+)\s*" + _EN_UNIT
                      + r"[^\n.;]{0,24}?\b(?:get|free|gift|bonus|extra)\b[^\n.;\d]{0,12}?(\d+)\s*" + _EN_UNIT,
                      re.IGNORECASE)
_UNIT_DAYS = {"月": 30, "周": 7, "星期": 7, "礼拜": 7, "天": 1, "日": 1, "年": 365,
              "month": 30, "week": 7, "day": 1}
_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _number(text: str) -> float | None:
    if text.isdigit():
        return float(text)
    if text == "半":
        return 0.5
    if "十" in text:
        tens, _, ones = text.partition("十")
        if len(tens) > 1 or len(ones) > 1:
            return None
        value = (_CN_DIGITS.get(tens, 0) if tens else 1) * 10 + (_CN_DIGITS.get(ones, 0) if ones else 0)
        return float(value) if (not tens or tens in _CN_DIGITS) and (not ones or ones in _CN_DIGITS) else None
    return float(_CN_DIGITS[text]) if text in _CN_DIGITS else None


def _days(number: str, unit: str) -> float | None:
    value = _number(number)
    per = _UNIT_DAYS.get(unit.lower().rstrip("s"))
    return None if value is None or per is None else value * per


def recharge_tiers(text: str) -> set[tuple[float, float]]:
    """原文里写出的「充 N 送 M」档（按天归一）。月按 30 天、周按 7 天。"""
    tiers = set()
    for pattern in (_TIER, _EN_TIER):
        for match in pattern.finditer(text):
            recharge, gift = _days(match[1], match[2]), _days(match[3], match[4])
            if recharge and gift:
                tiers.add((recharge, gift))
    return tiers


def other_packages_apply(text: str) -> bool:
    """原文写明其他 / 所有包也享受（其后一小段内有「享受 / 适用」且未被否定）。"""
    compact = re.sub(r"[ \t　]+", "", text)
    if _ANY_PACKAGE.search(compact):
        return True
    for match in _OTHER_PACKAGE.finditer(compact):
        window = re.split(r"[\n。；;]", compact[match.end():match.end() + _WINDOW], maxsplit=1)[0]
        before = compact[max(0, match.start() - 4):match.start()]
        if _ENJOY.search(window) and not _NEGATED.search(window) and not re.search(r"除|不含|不包括", before):
            return True
    for match in _EN_OTHER_PACKAGE.finditer(text):
        around = text[max(0, match.start() - 24):match.end() + 24]
        if not _EN_NEGATED.search(around):
            return True
    return False


# ---- 本条原文 ----

def _spans(parsed: Parsed | None) -> list[tuple[int, int] | None]:
    spans = []
    for ref in getattr(parsed, "drafts", ()) or ():
        span = getattr(getattr(ref, "parsed", None), "source_span", None)
        if span is None:
            span = getattr(ref, "source_span", None)
        spans.append(tuple(span) if isinstance(span, (tuple, list)) and len(span) == 2 else None)
    return spans


def item_text(text: str, spans: Sequence[tuple[int, int] | None], index: int | None) -> str:
    """本条主段 + 不属于任何一条的共享段落（前言、备注）；本条段落取不到时用整封。"""
    span = spans[index] if index is not None and 0 <= index < len(spans) else None
    if span is None or not 0 <= span[0] < span[1] <= len(text):
        return text
    covered = [False] * len(text)
    for other in spans:
        if other is not None and 0 <= other[0] < other[1] <= len(text):
            for i in range(other[0], other[1]):
                covered[i] = True
    shared = "".join(ch if not covered[i] else "\n" for i, ch in enumerate(text))
    return text[span[0]:span[1]] + "\n" + shared


# ---- 3. 补全天数 ----

def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and float(value).is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _draft_value(parsed: Parsed | None, index: int | None, name: str) -> Any:
    drafts = getattr(parsed, "drafts", ()) or ()
    if index is None or not 0 <= index < len(drafts):
        return None
    draft = getattr(getattr(drafts[index], "policy", None), "draft", None)
    return getattr(getattr(draft, name, None), "value", None)


def _day_value(item: PlanItem, parsed: Parsed | None, name: str) -> int | None:
    value = (item.values or {}).get(name)
    return _int(value if value is not None else _draft_value(parsed, item.draft_index, name))


def _model_filled(parsed: Parsed | None, index: int | None, name: str) -> bool:
    drafts = getattr(parsed, "drafts", ()) or ()
    if index is None or not 0 <= index < len(drafts):
        return False
    export = getattr(drafts[index], "export", None)
    try:
        row = export["drafts"][index]
        return row["field_results"][name]["source"] == MODEL_SOURCE
    except (TypeError, KeyError, IndexError):
        return False


def fill_mismatches(items: Sequence[PlanItem], parsed: Parsed | None) -> dict[int, tuple[str, str]]:
    """条目位置 → (字段, 中文名)：同优惠类型、另一天数相同的条目里本字段取值不一致，且本条该字段为模型补全。"""
    out: dict[int, tuple[str, str]] = {}
    for name, other, label in DAY_FIELDS:
        groups: dict[tuple, list[tuple[int, int, bool]]] = {}
        for pos, item in enumerate(items):
            value = _day_value(item, parsed, name)
            if value is None:
                continue
            key = (item.benefit_type, _day_value(item, parsed, other))
            groups.setdefault(key, []).append((pos, value, _model_filled(parsed, item.draft_index, name)))
        for members in groups.values():
            if len({value for _, value, _ in members}) < 2:
                continue
            for pos, _, filled in members:
                if filled:
                    out.setdefault(pos, (name, label))
    return out


# ---- 入口 ----

def _block(item: PlanItem, reason: str, field: str, code: str) -> PlanItem:
    if not item.buildable:
        # 本来就不建的条目保留原因；只把测试档口径可建一并撤下。
        return replace(item, buildable_test=False)
    return replace(item, buildable=False, buildable_test=False, reason=reason, reason_code=reason,
                   reason_side=SIDE_PARSE, parse_reasons=(*item.parse_reasons, (field, code)))


def guard_plan(plan: Plan | None, parsed: Parsed | None, text: str) -> Plan | None:
    """只对本来会建（含测试档口径可建）的条目判定；命中即不建，原因见模块说明。
    判定本身出错时返回 None，主路按「建单前置核对异常」整封不建（保守方向）。"""
    if plan is None or not plan.items:
        return plan
    try:
        return _guard(plan, parsed, text)
    except Exception:
        _LOG.warning("approval_guard_failed count=1")
        return None


def _guard(plan: Plan, parsed: Parsed | None, text: str) -> Plan:
    spans = _spans(parsed)
    mismatches = fill_mismatches(plan.items, parsed)
    items = []
    for pos, item in enumerate(plan.items):
        if item.buildable or item.buildable_test:
            source = item_text(text or "", spans, item.draft_index)
            if other_packages_apply(source):
                item = _block(item, OTHER_PACKAGES, "packages", CODE_OTHER_PACKAGES)
            elif len(recharge_tiers(source)) > 1:
                item = _block(item, MULTI_TIER, "recharge_days", CODE_MULTI_TIER)
            elif pos in mismatches:
                name, label = mismatches[pos]
                item = _block(item, FILL_MISMATCH.format(label=label), name, CODE_FILL_MISMATCH)
        items.append(item)
    return replace(plan, items=tuple(items))


def blocked_reasons() -> Mapping[str, str]:
    """固定文案清单（归类测试用）。"""
    return {CODE_OTHER_PACKAGES: OTHER_PACKAGES, CODE_MULTI_TIER: MULTI_TIER,
            CODE_FILL_MISMATCH: FILL_MISMATCH.format(label="赠送天数")}
