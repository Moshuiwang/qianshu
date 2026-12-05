"""演练 P0 防护（0.8.0，Trace #259 S-1-6；产品文档 6.4 F4.1e）：三类「会建错正式单」的情形一律不建、转人工。

080 只读演练把会建条目与人工实际配置逐字段比对，判出三类 P0。口径「宁可不建」：只拦不改，不自动展开节目包、
不改写充值档与天数（展开范围属产品取舍）。判定全部是确定规则（不调用模型），只作用于本来会建的条目，
其余条目原样返回。

修复轮（PR #266 审核）：逐句规则漏写法（反向语序、局部例外、省略第二个「充」、繁体全角、尾注归属），
① ② 改为粗粒度整封口径：判定文本一律用整封原文（已遮盖地址），先 NFKC 归一、常用繁简映射、去换行与空白，
不按条目切段，不做否定与例外判断；命中即整封所有会建条目不建。

1. 多包适用：整封出现「其他 / 其它 / 其余 / 所有 / 全部 / 任意 / 任何 / 各 / 不限」与「包 / 套餐 / 节目包 / 产品」
   的组合（或英文 other / any / all / every 与 package / bouquet / plan 的组合）。
2. 多档充值：整封抽出「数字 + 天 / 日 / 周 / 星期 / 月 / 个月 / 年」时长；前面紧挨「送 / 赠 / 免费 / 多看 / 看 /
   free / bonus / extra」的计为赠送档，前面紧挨「充 / 买 / 购 / recharge / pay / buy」的计为充值档。
   整封不同赠送档（按天换算去重）≥2，或整封不同充值时长 ≥2（收口轮由「同一句」放宽为整封），
   或不带单位的不同「充 N 送 M」≥2（「充一送一」按月计入）。收口轮另补范围词、包词与动词，并上首轮逐句规则，即判多档。
   宁多拦：同封两条政策各自单档但赠送值不同也会被拦。
3. 补全天数不一致：同一申请里同优惠类型、另一天数相同的条目，充值 / 赠送天数取值不一致，
   且其中有模型补全的取值 → 这些模型补全的条目都不建（无法证明哪一条对）。同封只有一条补全时不拦（残余记账）。

原因文字是固定文案，不带申请原文；群汇报归入「需人工确认取值」。
"""

from __future__ import annotations

import logging
import re
import unicodedata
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

# ---- 归一 ----
_TRAD = str.maketrans({
    "個": "个", "週": "周", "贈": "赠", "適": "适", "選": "选", "種": "种", "餘": "余", "於": "于", "費": "费",
    "買": "买", "購": "购", "優": "优", "參": "参", "與": "与", "節": "节", "兩": "两", "禮": "礼", "為": "为",
    "無": "无", "價": "价", "時": "时", "間": "间", "長": "长", "門": "门", "這": "这", "級": "级", "內": "内",
    "務": "务", "戶": "户", "類": "类", "產": "产", "質": "质", "續": "续", "應": "应", "當": "当", "額": "额",
    "條": "条", "張": "张", "從": "从", "單": "单", "雙": "双", "觀": "观", "閱": "阅", "訂": "订", "閒": "闲",
})


def normalize(text: str) -> str:
    """NFKC（全角转半角）+ 常用繁简映射 + 去掉换行与空白。"""
    text = unicodedata.normalize("NFKC", text or "").translate(_TRAD)
    return re.sub(r"\s+", "", text)


# ---- 1. 多包适用 ----
# 范围词与包词之间至多隔 8 个字（不跨标点）；「不限制用户升降包」这类升降包写法不算范围用语。
_SCOPE = re.compile(r"(?:其他|其它|其余|别的|所有|全部|全包|任意|任何|任一|每个|各|不限|全)[^。，,；;：:！!？?、]{0,8}?"
                    r"(?:节目包|套餐|产品|档位|档|bouquet|包(?!括|含))", re.IGNORECASE)
_EN_SCOPE = re.compile(r"\b(?:other|any|all|every)\b(?:\s+\w+){0,2}?\s+(?:packages?|bouquets?|plans?)\b",
                       re.IGNORECASE)


def other_packages_apply(text: str) -> bool:
    """整封出现范围用语与包 / 套餐的组合即命中；不做否定与例外判断（宁可不建）。"""
    english = unicodedata.normalize("NFKC", text or "")
    from . import guard_legacy

    hit = any("升降" not in match[0] for match in _SCOPE.finditer(normalize(text)))
    # 并上首轮逐句规则（guard_legacy），任一命中即算，杜绝改口径带来的回退。
    return bool(hit or _EN_SCOPE.search(english) or guard_legacy.other_packages_apply(text or ""))


# ---- 2. 多档充值 ----
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_UNIT_DAYS = {"天": 1, "日": 1, "周": 7, "星期": 7, "礼拜": 7, "月": 30, "年": 365,
              "day": 1, "week": 7, "month": 30, "year": 365}
_DURATION = re.compile(r"(\d+(?:\.\d+)?|[零一二两三四五六七八九十]+|半)(?:个)?(星期|礼拜|天|日|周|月|年)")
_EN_DURATION = re.compile(r"(\d+)\s*(day|week|month|year)s?\b", re.IGNORECASE)
_DATES = re.compile(r"\d{4}年(?:\d{1,2}月(?:\d{1,2}[日号])?)?|\d{1,2}月\d{1,2}[日号]|\d{4}[./-]\d{1,2}(?:[./-]\d{1,2})?")
_GIFT_MARK = re.compile(r"送|赠|免费|看|奖励|延长")          # 含「多看」「加送」「多赠」
_RECHARGE_MARK = re.compile(r"充|买|购|续|缴费")              # 含「续费」
_EN_GIFT = re.compile(r"\b(?:free|bonus|extra|gift|get)\b", re.IGNORECASE)
_EN_RECHARGE = re.compile(r"\b(?:recharge|pay|buy|subscribe|purchase)\b", re.IGNORECASE)
_EN_GIFT_AFTER = re.compile(r"^\s*(?:free|bonus|extra)\b", re.IGNORECASE)
_LOOKBACK = 6
_EN_LOOKBACK = 24
_SENTENCE = re.compile(r"[。；;!！?？]")   # 不按换行切：换行可能断在一句中间
_NUM = r"(\d+|[零一二两三四五六七八九十]+)"
# 不带单位的「充 N 送 M」（如「充1送1，充3送2」）：第二个数后不跟时长单位。
# 不带单位的「充一送一」按月计（惯常写法），与带单位的赠送档合并比较。
_BARE = re.compile(r"(?:充|买|续费|续|缴费)值?" + _NUM + r"[^\d送赠]{0,3}?(?:赠送|送|赠)" + _NUM + r"(?!\d|个|星期|礼拜|天|日|周|月|年)")


def _last(pattern: re.Pattern, text: str) -> int:
    found = [m.start() for m in pattern.finditer(text)]
    return found[-1] if found else -1


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        pass
    if text == "半":
        return 0.5
    if "十" in text:
        tens, _, ones = text.partition("十")
        if len(tens) > 1 or len(ones) > 1 or (tens and tens not in _CN_DIGITS) or (ones and ones not in _CN_DIGITS):
            return None
        return float((_CN_DIGITS[tens] if tens else 1) * 10 + (_CN_DIGITS[ones] if ones else 0))
    return float(_CN_DIGITS[text]) if text in _CN_DIGITS else None


def _durations(sentence: str) -> tuple[set[float], set[float], set[tuple[float, float]]]:
    """一句里的（赠送档, 充值档, 不带单位的充送对），按天换算。时长前若干字内最近的标记决定归属。"""
    gifts, recharges = set(), set()
    plain = _DATES.sub("|", normalize(sentence))
    for match in _DURATION.finditer(plain):
        value = _number(match[1])
        if not value:
            continue
        days = value * _UNIT_DAYS[match[2]]
        before = plain[max(0, match.start() - _LOOKBACK):match.start()]
        gift, recharge = _last(_GIFT_MARK, before), _last(_RECHARGE_MARK, before)
        if gift > recharge:
            gifts.add(days)
        elif recharge > gift:
            recharges.add(days)
    bare = set()
    for match in _BARE.finditer(plain):
        r, g = _number(match[1]), _number(match[2])
        if r and g:
            bare.add((r, g))
    english = unicodedata.normalize("NFKC", sentence)
    for match in _EN_DURATION.finditer(english):
        days = float(match[1]) * _UNIT_DAYS[match[2].lower()]
        before = english[max(0, match.start() - _EN_LOOKBACK):match.start()]
        gift, recharge = _last(_EN_GIFT, before), _last(_EN_RECHARGE, before)
        if gift > recharge or (gift < 0 and recharge < 0 and _EN_GIFT_AFTER.search(english[match.end():])):
            gifts.add(days)
        elif recharge > gift:
            recharges.add(days)
    return gifts, recharges, bare


def multi_tier(text: str) -> bool:
    """整封口径：不同赠送档 ≥2，或不同充值时长 ≥2，或不带单位的不同「充 N 送 M」≥2。
    不带单位的「充 N 送 M」按月计入赠送档与充值档（「充1送1；充一周送一周」算两档）。
    并上首轮逐句规则（guard_legacy），任一命中即算。"""
    from . import guard_legacy

    raw = unicodedata.normalize("NFKC", text or "").translate(_TRAD)
    gifts: set[float] = set()
    recharges: set[float] = set()
    bare: set[tuple[float, float]] = set()
    for sentence in _SENTENCE.split(raw):
        g, r, b = _durations(sentence)
        gifts |= g
        recharges |= r
        bare |= b
    gifts |= {g * 30 for _, g in bare}
    recharges |= {r * 30 for r, _ in bare}
    if len(gifts) >= 2 or len(recharges) >= 2 or len(bare) >= 2:
        return True
    return len(guard_legacy.recharge_tiers(text or "")) > 1 or len(guard_legacy.recharge_tiers(raw)) > 1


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
    scope = other_packages_apply(text)
    tiers = multi_tier(text)
    mismatches = fill_mismatches(plan.items, parsed)
    items = []
    for pos, item in enumerate(plan.items):
        if item.buildable or item.buildable_test:
            if scope:
                item = _block(item, OTHER_PACKAGES, "packages", CODE_OTHER_PACKAGES)
            elif tiers:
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
