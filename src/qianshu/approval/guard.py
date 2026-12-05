"""原文复核（0.8.0 起；0.9.0 收窄为矛盾校验，Trace #270 S-1-1；产品文档 6.4 F4.1e）。

0.8.0 对「其他包也适用」「多档充值」两类写法整封不建；抽查误拦过半（多条单档被合计成多档、「任意包」后已列包、
范围词只描述用户对象、天数范围被当成时长）。0.9.0 起两类写法只作「触发」：由模型（approval/fill.py 的节目包
适用范围与充值档输出）逐条给出适用范围、展开后的完整节目包行与充值档，并附原文引句；本模块只做硬校验，不新增
按写法拦截的规则。判定全部是确定规则（不调用模型），只作用于本来会建（含测试档口径可建）的条目。

触发（整封原文，已遮盖地址；NFKC、常用繁简映射、去换行与空白，并上首版逐句规则 guard_legacy）：
1. 范围用语：「其他 / 其它 / 其余 / 所有 / 全部 / 任意 / 任何 / 各 / 不限」等与「包 / 套餐 / 节目包 / 产品」的组合，
   或英文 other / any / all / every 与 package / bouquet / plan 的组合。
2. 多个时长：整封不同赠送档（按天换算去重）≥2，或不同充值时长 ≥2，或不带单位的不同「充 N 送 M」≥2。

矛盾校验（任一不过即该条不建，原因为固定文案，不带原文）：
- 触发了范围用语：条目须有模型的适用范围说明（E1 原文明写其他包也适用 / G「任意包」后已逐一列包 /
  O 范围词只描述用户对象 / none 本条不涉及），非 none 的须附逐字出现在原文里的引句；整封至少一条非 none。
- 触发了多个时长：条目须有充值档列表，每档的引句逐字出现在原文里，且能独立证明该档（tier_quoted：时长按次数计，
  充值数不兼作赠送数，混入别档时长即无效）；整封原文的充值时长须被各条充值档合起来覆盖（_unclaimed）。
- 范围引句（E1 / G / O）须含范围用语；G 时引句里逐一查实的包须都在本条行里；模型列出缺包或 missing_packages
  不是列表即转人工；范围引句的排除写法须唯一查实且与最终行无交集（PR #272 审核修复轮 F1–F6）。
- E2（范围词让政策对未列出的包生效、又无列包）与 uncertain（含多国方案表）：不建。
- E1 展开：每行须在「本封点名包并集」（各条解析查实的包，不含模型补全的包）之内，本条原列的包须都在；整组须等于
  ① 本封点名并集（同公司同类型最近一条「配置完成」政策跨两个平台时取全部，否则取本条所在平台），或
  ② 同公司同类型最近一条「配置完成」政策的包集合（程序现查）；公司没有同类型历史、两者都对不上即不建。
  逐行查表唯一与建单后逐行回读仍由明道云侧照旧执行。
- 多档：档位换算须为正整数天、同一充值天数不得对应不同赠送天数；按比例（赠送 = 充值）落成「最短档 + 多买多送=是」，
  生效倍数仍须为 1（不放宽入口限制）；不按比例须每档一条政策，本条含多档即不建（不自动拆分）；
  只有一档时须与本条充值 / 赠送天数一致。
- 补全天数不一致（0.8.0 规则 3，保留）：同一申请里同优惠类型、另一天数相同的条目，充值 / 赠送天数取值不一致，
  且其中有模型补全的取值 → 这些模型补全的条目都不建。

原因文字是固定文案，群汇报归入「需人工确认取值」。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from .ports import Parsed, Plan, PlanItem, SIDE_PARSE

_LOG = logging.getLogger(__name__)
# 固定文案须含「其他包也适用」或「多档充值」或「同类条目不一致」（adapters.block_category 归「需人工确认取值」），
# 且含「需人工」（ports.reason_category 归「需人工核对」）。
OTHER_PACKAGES = "申请含其他包也适用类范围用语，本条节目包适用范围未说明或引句对不上原文，需人工核对"
MULTI_TIER = "申请含多档充值类时长，本条充值档未说明或引句对不上原文，需人工核对"
SCOPE_MANUAL = "申请写明其他包也适用，但未逐一列包或范围看不清，节目包需人工核对"
EXPAND_NO_HISTORY = "申请写明其他包也适用，同公司无同类型历史政策可定展开范围，节目包需人工核对"
EXPAND_OUT_OF_BOUND = "申请写明其他包也适用，展开的节目包行超出本封所列包或漏了本条所列包，需人工核对"
EXPAND_MISMATCH = "申请写明其他包也适用，展开的节目包行与历史依据集合都对不上，需人工核对"
TIER_CONFLICT = "申请写明多档充值，档位互相矛盾或换算不成整数天，需人工核对"
TIER_SPLIT = "申请写明多档充值且不按比例，须每档一条政策，本条需人工拆分"
TIER_MISMATCH = "申请写明多档充值，本条充值赠送天数与原文档位不一致，需人工核对"
TIER_MULTIPLIER = "申请写明多档充值，本条倍数不是 1，不放宽入口限制，需人工核对"
LISTED_MISSING = "申请含其他包也适用类或多档充值类写法，原文为本条写明的包未全部进入节目包行，需人工核对"
TIER_UNCLAIMED = "申请写明多档充值，原文有充值档未被任何政策认领，需人工核对"
EXPAND_EXCLUDED = "申请写明其他包也适用且有排除写法，排除的包查不实或与节目包行有交集，需人工核对"
EXPAND_SPECIAL = "申请写明其他包也适用，本条所列包含临时包、免费包等专用包，展开需人工核对"
EXPAND_NON_GIFT = "申请写明其他包也适用，升级权益与特价优惠不做多包展开，节目包需人工核对"
TIER_ITEM_UNCLAIMED = "申请写明多档充值，本条档位引句所在原句的充值档未全部由本条认领或定位不到原句，需人工核对"
SCOPE_LOCATE = "申请含其他包也适用类范围用语，本条范围引句定位不到原文整句，需人工核对"
EXPAND_REPLAN = "申请写明其他包也适用或多档充值，按展开结果重新核对未完成，需人工核对"
FILL_MISMATCH = "补全的{label}与同一申请同类条目不一致，需人工确认"
CODE_OTHER_PACKAGES = "other_packages_apply"
CODE_MULTI_TIER = "multi_recharge_tier"
CODE_FILL_MISMATCH = "fill_days_mismatch"
CODE_NON_GIFT = "expand_non_gift_type"   # 收敛轮 C5：独立原因码，全量演练单独统计
MODEL_SOURCE = "模型补全"
DAY_FIELDS = (("recharge_days", "gift_days", "充值天数"), ("gift_days", "recharge_days", "赠送天数"))
SCOPES = ("E1", "E2", "G", "O", "none", "uncertain")
GIFT_BENEFIT = "赠送时长"
ROWS_HINT_PREFIX = "节目包按申请所列"
BASIS_OWN_PLATFORM = "本封所列包并集（本条所在平台）"
BASIS_BOTH_PLATFORMS = "本封所列包并集（两平台，随同公司同类型最近一条政策）"
BASIS_HISTORY = "同公司同类型最近一条政策的包集合"
# 多档按比例落成最短档 + 多买多送时的「自动调整」（依据为固定说明，不写申请原文，F4.1b）。
TIER_FORM_LINE = "多档按最短档+多买多送配置（依据：原文多档按比例）"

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
_BARE = re.compile(r"(?:充|买|续费|续|缴费)值?" + _NUM + r"[^\d送赠]{0,3}?(?:赠送|送|赠)" + _NUM + r"(?!\d|[零一二两三四五六七八九十]|个|星期|礼拜|天|日|周|月|年)")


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




# ---- 4. 模型的适用范围与充值档：硬校验（0.9.0） ----

@dataclass(frozen=True)
class ItemExpansion:
    """一条的校验结果。scope 为 None 表示模型没给本条说明；block 为不建原因（固定文案）；
    changes 为要写回草稿的字段（字段 → (值, 依据)）；expect 为写回并重新核对后拟写入值须等于的值；lines 为「自动调整」。"""

    scope: str | None = None
    scope_ok: bool = False
    tiers_ok: bool = False
    block: str | None = None
    changes: Mapping[str, tuple[Any, str]] = field(default_factory=dict)
    expect: Mapping[str, Any] = field(default_factory=dict)
    lines: tuple[str, ...] = ()
    tiers: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class Expansion:
    """整封：条目序号（draft_index）→ 校验结果；any_scope 为整封至少一条有非 none 的有效适用范围说明。"""

    items: Mapping[int, ItemExpansion]
    any_scope: bool = False


def quoted(quote: Any, text: str) -> bool:
    """引句须逐字出现在申请原文里（已遮盖地址）；两边做与触发相同的归一（NFKC、繁简、去空白）。"""
    if not isinstance(quote, str):
        return False
    plain = normalize(quote)
    return len(plain) >= 2 and plain in normalize(text)


def quote_durations(quote: str) -> list[int]:
    """引句里写出的全部时长（按天，按出现次数计）：数字 / 中文数字 + 天日周月年，不带单位的「充 N 送 M」按月，
    「足月」按 30 天，英文 N day/week/month。"""
    raw = unicodedata.normalize("NFKC", quote or "").translate(_TRAD)
    plain = _DATES.sub("|", normalize(raw))
    days: list[int] = []
    for match in _DURATION.finditer(plain):
        value = _number(match[1])
        if value:
            days.append(round(value * _UNIT_DAYS[match[2]]))
    for match in _BARE.finditer(plain):
        for number in (match[1], match[2]):
            value = _number(number)
            if value:
                days.append(round(value * 30))
    for match in _EN_DURATION.finditer(raw):
        days.append(int(match[1]) * _UNIT_DAYS[match[2].lower()])
    days.extend(30 for _ in range(plain.count("足月")))   # 「充值足月」即充满一个月
    return days


def quote_days(quote: str) -> set[int]:
    """引句里写出的全部时长（按天，去重）。"""
    return set(quote_durations(quote))


_WATCH = re.compile(r"可看|观看|看|watch", re.IGNORECASE)


def tier_quoted(quote: str, recharge: int, gift: int, single: bool = True) -> bool:
    """引句能否独立证明这一档（修复轮 F1，收敛轮 C1）：时长按次数计，充值数不能兼作赠送数。
    充值时长须出现；赠送 = 充值时该时长须至少出现 2 次；赠送 ≠ 充值时须写出 g。
    「总可看时长 r+g」的解释只用于单档（single），且引句里须有「看 / 可看 / 观看」这类写合计可看时长的词。
    引句里出现允许范围以外的时长即无效（引句混入了别的档）。"""
    days = quote_durations(quote)
    total = single and bool(_WATCH.search(normalize(quote))) and recharge + gift in days
    allowed = {recharge, gift} | ({recharge + gift} if total else set())
    if recharge not in days or any(d not in allowed for d in days):
        return False
    if total:
        return True
    if gift == recharge:
        return days.count(recharge) >= 2
    return gift in days


# 原句定位（收敛轮 C2 / C4）：按句末标点与换行切分整封原文。
_SENT_END = re.compile(r"[。；;!！?？\n\r]")


def sentences(text: str) -> list[str]:
    raw = unicodedata.normalize("NFKC", text or "").translate(_TRAD)
    return [piece for piece in (normalize(part) for part in _SENT_END.split(raw)) if piece]


def locate(quote: Any, text: str) -> list[str] | None:
    """引句所在的原句（归一后）；引句跨句、为空或在任何一句里都找不到时返回 None。
    同一引句出现在多句里时全部返回（调用方须对每一句都成立，保守）。"""
    if not isinstance(quote, str):
        return None
    plain = normalize(unicodedata.normalize("NFKC", quote).translate(_TRAD)).strip("。；;!！?？")
    if len(plain) < 2 or _SENT_END.search(plain):
        return None
    hits = [sentence for sentence in sentences(text) if plain in sentence]
    return hits or None


_RANGE = re.compile(r"(?:\d+|[零一二两三四五六七八九十]+)(?:个)?(?:星期|礼拜|天|日|周|月|年)?[-~—至到]"
                    r"(?:\d+|[零一二两三四五六七八九十]+)(?:个)?(?:星期|礼拜|天|日|周|月|年)")


def recharge_durations(text: str) -> set[int]:
    """整封原文的充值时长集合（按天），沿用多档触发的逐句抽取（日历月份照旧）；不带单位的「充 N 送 M」按月。"""
    raw = unicodedata.normalize("NFKC", text or "").translate(_TRAD)
    out: set[int] = set()
    for sentence in _SENTENCE.split(raw):
        # 天数范围（如「0-180 天」「二至五个月」）描述用户对象，不是充值档（080 误拦第 4 类）。
        _, recharges, bare = _durations(_RANGE.sub("|", normalize(sentence)))
        out |= {round(r) for r in recharges}
        out |= {round(r * 30) for r, _ in bare}
    return {d for d in out if d > 0}


def platform(name: str) -> str | None:
    """包名的平台前缀（下划线前一段，小写）；没有下划线返回 None。"""
    head, sep, _ = (name or "").partition("_")
    return head.casefold() if sep and head else None


def _key(name: Any) -> str:
    return normalize("" if name is None else str(name)).replace("-", "_").casefold()


def _rows(value: Any) -> list[tuple[str, str | None]] | None:
    """草稿或拟写入值里的节目包行 → [(当前包, 受赠包)]；格式不对返回 None。"""
    if not isinstance(value, (list, tuple)) or not value:
        return None
    rows = []
    for row in value:
        current = row.get("current_package") if isinstance(row, Mapping) else getattr(row, "current_package", None)
        gift = row.get("gift_package") if isinstance(row, Mapping) else getattr(row, "gift_package", None)
        if not isinstance(current, str) or not current.strip():
            return None
        rows.append((current, gift if isinstance(gift, str) and gift else None))
    return rows


def _special(name: str) -> bool:
    from ..mingdao.flow import special_package

    return special_package(name)


def named_packages(parsed: Parsed | None) -> dict[str, tuple[str, str | None]]:
    """本封点名包并集：各条解析查实的节目包行（不含模型补全的），按当前包归一名 → (当前包, 受赠包)。
    同一当前包对应不同受赠包时不收（无法唯一取行）；临时包、免费包等专用包（mingdao.flow.special_package，
    按包名规则）不收，避免经别的政策混进展开（修复轮 F5）。"""
    out: dict[str, tuple[str, str | None]] = {}
    clash: set[str] = set()
    for index in range(len(getattr(parsed, "drafts", ()) or ())):
        if _model_filled(parsed, index, "packages"):
            continue
        for current, gift in _rows(_draft_value(parsed, index, "packages")) or ():
            if _special(current):
                continue
            key = _key(current)
            if key in out and out[key] != (current, gift):
                clash.add(key)
            out.setdefault(key, (current, gift))
    return {key: row for key, row in out.items() if key not in clash}


def mentions(segment: str, names: Mapping[str, str]) -> tuple[set[str], bool]:
    """segment 里写到的包（names 为归一名 → 包名）：先按全名找，再在去掉全名后的剩余文字里按下划线后的简称
    （至少 3 个字符）找；同一简称对得上多个包即为有歧义。返回 (归一名集合, 有歧义)。"""
    seg = _key(segment)
    found: set[str] = set()
    for key in sorted(names, key=len, reverse=True):
        if key and key in seg:
            found.add(key)
            seg = seg.replace(key, "|")
    by_short: dict[str, set[str]] = {}
    for key in names:
        short = key.partition("_")[2]
        if key not in found and len(short) >= 3:
            by_short.setdefault(short, set()).add(key)
    ambiguous = False
    for short, keys in by_short.items():
        if short in seg:
            ambiguous = ambiguous or len(keys) > 1
            found |= keys
    return found, ambiguous


# 排除写法（修复轮 F4）：「除 / 不含 / 不包括 / 以外 / except / excluding」等。
_EXCLUDE_AFTER = re.compile(r"(?<![解删消免扣去])除(?!夕)了?|不含|不包括|不包含|排除|\bexcept\b|\bexcluding\b|"
                            r"\bother\s+than\b|\bbut\s+not\b", re.IGNORECASE)
_EXCLUDE_BEFORE = re.compile(r"以外|之外")
_CLAUSE_END = re.compile(r"[。，,；;！!？?]")


def excluded_segments(quote: str) -> list[str]:
    """引句里排除写法所指的文字段：「除 / 不含…」取其后到句读，「以外 / 之外」取句读起到该词（与前面的「除」重叠无妨）。"""
    raw = unicodedata.normalize("NFKC", quote or "").translate(_TRAD)
    out = []
    for match in _EXCLUDE_AFTER.finditer(raw):
        stop = _CLAUSE_END.search(raw, match.end())
        out.append(raw[match.end():stop.start() if stop else len(raw)])
    for match in _EXCLUDE_BEFORE.finditer(raw):
        starts = [m.end() for m in _CLAUSE_END.finditer(raw, 0, match.start())]
        out.append(raw[starts[-1] if starts else 0:match.start()])
    return out


def _int_days(value: Any) -> int | None:
    days = _int(value)
    return days if days is not None and days > 0 else None


def _check_tiers(tiers: Any, item: PlanItem, text: str) -> tuple[bool, str | None, dict, dict, tuple[str, ...]]:
    """返回 (说明有效, 不建原因, 写回字段, 期望值, 自动调整)。说明无效时原因为 None，由触发判定决定是否拦。"""
    if not isinstance(tiers, list) or not tiers:
        return False, None, {}, {}, ()
    pairs = []
    for tier in tiers:
        if not isinstance(tier, Mapping) or not quoted(tier.get("quote"), text):
            return False, None, {}, {}, ()
        recharge, gift = tier.get("recharge_days"), tier.get("gift_days")
        r, g = _int_days(recharge), _int_days(gift)
        if r is None or g is None:
            return True, TIER_CONFLICT, {}, {}, ()
        if not tier_quoted(tier["quote"], r, g, single=len(tiers) == 1):
            return False, None, {}, {}, ()
        pairs.append((r, g))
    tiers_set = sorted(set(pairs))
    if len({r for r, _ in tiers_set}) != len(tiers_set):
        return True, TIER_CONFLICT, {}, {}, ()
    values = item.values or {}
    current = (_int(values.get("recharge_days")), _int(values.get("gift_days")))
    if len(tiers_set) == 1:
        return (True, None, {}, {}, ()) if tiers_set[0] == current else (True, TIER_MISMATCH, {}, {}, ())
    if item.benefit_type != GIFT_BENEFIT or any(r != g for r, g in tiers_set):
        return True, TIER_SPLIT, {}, {}, ()
    if _int(values.get("effective_multiplier")) not in (None, 1):
        return True, TIER_MULTIPLIER, {}, {}, ()
    short = tiers_set[0][0]
    shown = "、".join(f"{r}/{g}" for r, g in tiers_set)
    line = f"多档充值（{shown} 天，按比例）落成最短档 {short}/{short} 天 + 多买多送=是，生效倍数 1"
    form = TIER_FORM_LINE
    want = {"recharge_days": short, "gift_days": short, "repeat_bonus": "是"}
    basis = "原文多档按比例，取最短档并允许多买多送"
    changes = {name: (value, basis) for name, value in want.items() if values.get(name) != value}
    return True, None, changes, want, (form, line)


def _pool(*groups: Any) -> dict[str, str]:
    """归一名 → 包名：合并本封点名并集、本条行、模型列出的包与历史包（只用于在引句里找包）。"""
    out: dict[str, str] = {}
    for group in groups:
        for entry in group or ():
            if isinstance(entry, tuple):
                name = entry[0]
            elif isinstance(entry, Mapping):
                name = entry.get("current_package")
            else:
                name = entry
            if isinstance(name, str) and name.strip():
                out.setdefault(_key(name), name)
    return out


def _check_packages(scope: str, entry: Mapping[str, Any], item: PlanItem, named: Mapping[str, tuple[str, str | None]],
                    history: Sequence[Any] | None, text: str = "") -> tuple[str | None, dict, dict, tuple[str, ...]]:
    """按模型的适用范围核对节目包：返回 (不建原因, 写回字段, 期望值, 自动调整)。G / O / none 不展开，照用本条原列的包。"""
    if scope in ("E2", "uncertain"):
        return SCOPE_MANUAL, {}, {}, ()
    rows = entry.get("packages")
    model_names = [row.get("current_package") if isinstance(row, Mapping) else row
                   for row in (rows if isinstance(rows, list) else ())]
    own = _rows((item.values or {}).get("packages"))
    hist = _rows(list(history or ())) if history else None
    pool = _pool(named.values(), own, model_names, hist)
    quote = (entry.get("package_scope") or {}).get("quote") or ""
    scope_sentences = locate(quote, text) if scope != "none" else []
    own_keys = {_key(c) for c, _ in own or ()}
    if scope == "G":
        # F3 / C3：「任意包」后的列举项逐项须唯一查实且都在本条行里；任一项查不实、项数与查实数不等即转人工。
        listed = enumerated(quote)
        found: set[str] = set()
        for piece in listed:
            hit, ambiguous = mentions(piece, pool)
            if ambiguous or len(hit) != 1:
                return LISTED_MISSING, {}, {}, ()
            found |= hit
        if not listed or len(found) != len(listed) or not found <= own_keys:
            return LISTED_MISSING, {}, {}, ()
    if scope != "none" and scope_sentences is None:
        return SCOPE_LOCATE, {}, {}, ()
    excluded: set[str] = set()
    # F4 / C4：排除写法在引句所在的整句上找，不只看引句。
    for segment in [seg for sentence in scope_sentences or () for seg in excluded_segments(sentence)]:
        # F4：排除的包须唯一查实，且与最终行无交集（交集在下面按最终行核）。
        found, ambiguous = mentions(segment, pool)
        if ambiguous or not found:
            return EXPAND_EXCLUDED, {}, {}, ()
        excluded |= found
    if scope != "E1":
        return (EXPAND_EXCLUDED, {}, {}, ()) if excluded & own_keys else (None, {}, {}, ())
    if item.benefit_type != GIFT_BENEFIT:
        return EXPAND_NON_GIFT, {}, {}, ()   # C5：多包展开只对赠送时长开放
    if not own:
        return EXPAND_OUT_OF_BOUND, {}, {}, ()
    if any(_special(c) for c, _ in own):
        return EXPAND_SPECIAL, {}, {}, ()
    if not hist:
        return EXPAND_NO_HISTORY, {}, {}, ()
    names = []
    for name in model_names:
        if not isinstance(name, str) or _key(name) not in named:
            return EXPAND_OUT_OF_BOUND, {}, {}, ()
        names.append(_key(name))
    chosen = set(names)
    if not chosen or not own_keys <= chosen:
        return EXPAND_OUT_OF_BOUND, {}, {}, ()
    hist_keys = {_key(c) for c, _ in hist}
    candidates: list[tuple[set[str], str]] = []
    plats = {platform(c) for c, _ in hist}
    own_plats = {platform(c) for c, _ in own}
    if None not in plats and None not in own_plats and all(platform(row[0]) for row in named.values()):
        if len(plats) >= 2:
            candidates.append((set(named), BASIS_BOTH_PLATFORMS))
        else:
            candidates.append(({k for k, row in named.items() if platform(row[0]) in own_plats}, BASIS_OWN_PLATFORM))
    if hist_keys <= set(named):
        candidates.append((hist_keys, BASIS_HISTORY))
    basis = next((label for group, label in candidates if group == chosen), None)
    if basis is None:
        return EXPAND_MISMATCH, {}, {}, ()
    if excluded & chosen:
        return EXPAND_EXCLUDED, {}, {}, ()
    # F6：展开只借当前包名，受赠包取「当前包_copy」（只有赠送时长会走到这里，C5）。
    value = [{"current_package": c, "gift_package": g} for c, g in own]
    for key in sorted(chosen - own_keys):
        current = named[key][0]
        value.append({"current_package": current, "gift_package": f"{current}_copy"})
    if any(_special(row["current_package"]) for row in value):
        return EXPAND_SPECIAL, {}, {}, ()   # F5：最终行复核
    line = expansion_line(basis, [row["current_package"] for row in value], history)
    changes = {} if len(value) == len(own) else {"packages": (value, f"申请写明其他包也适用，按{basis}展开")}
    return None, changes, {"packages": value}, (line,)


def _scope_of(names: Sequence[str]) -> str | None:
    plats = [platform(name) for name in names]
    if not plats or None in plats:
        return None
    return "多平台" if len(set(plats)) >= 2 else "单平台"


def expansion_line(basis: str, names: Sequence[str], history: Any) -> str:
    """展开行的「自动调整」（S-1-3，G740）：固定格式，写依据历史的日期与平台口径，不写包名；
    取不到历史日期或口径时写「未知」，不阻断建单。日期为 YYYY-MM-DD（群汇报号码遮盖保护日期，见 feishu.report）。"""
    created = getattr(history, "created", None)
    day = created if isinstance(created, str) and created else "未知"
    rows = _scope_of(names) or "未知口径"
    hist_names = [name for name, _ in (_rows(list(history or ())) or ())]
    hist_scope = getattr(history, "scope", None) or _scope_of(hist_names) or "未知"
    if basis == BASIS_HISTORY:
        return f"节目包按同公司 {day} 同类型政策展开：{rows} {len(names)} 行"
    return f"节目包按本封点名包并集展开：{rows} {len(names)} 行（同公司 {day} 同类型政策为{hist_scope}）"


def enumerated(quote: str) -> list[str]:
    """G 引句里的列举项：有括号取括号内，否则取整句；按「、 , ， / 和 及 与 and」切分，去掉空项。"""
    raw = unicodedata.normalize("NFKC", quote or "").translate(_TRAD)
    inner = re.findall(r"[(（]([^()（）]*)[)）]", raw)
    body = " ".join(inner) if inner else raw
    pieces = re.split(r"[、,，/]|和|及|与|\band\b", body, flags=re.IGNORECASE)
    return [piece.strip() for piece in pieces if piece.strip()]


def _own_sentences_claimed(tiers: Any, text: str) -> bool:
    """收敛轮 C2：每档引句所在原句里出现的全部充值时长，都须由本条自己的充值档认领；定位不到原句即不成立。"""
    own = {r for r, _ in _tier_pairs(tiers)}
    for tier in tiers if isinstance(tiers, list) else ():
        found = locate(tier.get("quote") if isinstance(tier, Mapping) else None, text)
        if found is None:
            return False
        if any(not recharge_durations(sentence) <= own for sentence in found):
            return False
    return True


def _tier_pairs(tiers: Any) -> tuple[tuple[int, int], ...]:
    pairs = []
    for tier in tiers if isinstance(tiers, list) else ():
        r, g = _int_days(tier.get("recharge_days")), _int_days(tier.get("gift_days"))
        if r is not None and g is not None:
            pairs.append((r, g))
    return tuple(pairs)


def evaluate(reply: Any, plan: Plan | None, parsed: Parsed | None, text: str,
             history: Mapping[int, Sequence[Any] | None] | None = None) -> Expansion:
    """reply 为模型输出 {"policies": {条目序号: {"package_scope": {"value", "quote"}, "packages": [...],
    "missing_packages": [...], "tiers": [...]}}}；取不到时各条都按「没有说明」处理。
    history 为条目序号 → 同公司同类型最近一条「配置完成」政策的节目包行（现查）。"""
    policies = reply.get("policies") if isinstance(reply, Mapping) else None
    policies = policies if isinstance(policies, Mapping) else {}
    named = named_packages(parsed)
    out: dict[int, ItemExpansion] = {}
    any_scope = False
    for item in getattr(plan, "items", ()) or ():
        index = item.draft_index
        if index is None or not (item.buildable or item.buildable_test):
            continue
        entry = policies.get(str(index), policies.get(index))
        if not isinstance(entry, Mapping):
            out[index] = ItemExpansion()
            continue
        scope_entry = entry.get("package_scope")
        value = scope_entry.get("value") if isinstance(scope_entry, Mapping) else None
        scope = value if value in SCOPES else None
        quote = scope_entry.get("quote") if isinstance(scope_entry, Mapping) else None
        scope_ok = scope == "none" or (scope is not None and quoted(quote, text))
        if scope_ok and scope in ("E1", "G", "O") and not other_packages_apply(quote):
            scope_ok = False   # F3：引句须含触发它的范围用语，否则视同没说明
        any_scope = any_scope or (scope_ok and scope != "none")
        tiers_ok, block, changes, expect, lines = _check_tiers(entry.get("tiers"), item, text)
        if tiers_ok and block is None and not _own_sentences_claimed(entry.get("tiers"), text):
            block = TIER_ITEM_UNCLAIMED
        missing = entry.get("missing_packages")
        if block is None and (not isinstance(missing, list)
                              or any(not isinstance(m, str) or m.strip() for m in missing)):
            # 模型列出原文为本条写明却不在行里的包，或这一项不是列表（异常）：转人工。
            block = LISTED_MISSING
        if scope_ok and block is None:
            reason, more, wanted, extra = _check_packages(scope, entry, item, named, (history or {}).get(index), text)
            block = reason
            if reason is None:
                changes, expect, lines = {**changes, **more}, {**expect, **wanted}, (*extra, *lines)
        out[index] = ItemExpansion(scope=scope, scope_ok=scope_ok, tiers_ok=tiers_ok, block=block,
                                   changes=changes if block is None else {},
                                   expect=expect if block is None else {}, lines=lines if block is None else (),
                                   tiers=_tier_pairs(entry.get("tiers")) if tiers_ok else ())
    return Expansion(out, any_scope)


def _pair_keys(rows: Any) -> list[tuple[str, str | None]] | None:
    got = _rows(rows)
    return None if got is None else [(_key(c), _key(g) if g else None) for c, g in got]


def _matches(item: PlanItem, expect: Mapping[str, Any]) -> bool:
    """写回并重新核对后，拟写入值须等于期望值（节目包按完整的（当前包，受赠包）对比较，修复轮 F6）。"""
    values = item.values or {}
    for name, want in expect.items():
        if name == "packages":
            got = _pair_keys(values.get("packages"))
            if got is None or got != _pair_keys(want):
                return False
        elif values.get(name) != want:
            return False
    return True


# ---- 入口 ----

def _block(item: PlanItem, reason: str, field_name: str, code: str) -> PlanItem:
    if not item.buildable:
        # 本来就不建的条目保留原因；只把测试档口径可建一并撤下。
        return replace(item, buildable_test=False)
    return replace(item, buildable=False, buildable_test=False, reason=reason, reason_code=reason,
                   reason_side=SIDE_PARSE, parse_reasons=(*item.parse_reasons, (field_name, code)))


def guard_plan(plan: Plan | None, parsed: Parsed | None, text: str,
               expansion: Expansion | None = None) -> Plan | None:
    """只对本来会建（含测试档口径可建）的条目判定；不过即不建，原因见模块说明。
    expansion 为模型说明的校验结果（approval/fill.py 的 run_expansion）；None 表示没有模型说明。
    判定本身出错时返回 None，主路按「建单前置核对异常」整封不建（保守方向）。"""
    if plan is None or not plan.items:
        return plan
    try:
        return _guard(plan, parsed, text, expansion)
    except Exception:
        _LOG.warning("approval_guard_failed count=1")
        return None


def _unclaimed(plan: Plan, parsed: Parsed | None, text: str, found: Mapping[int, ItemExpansion]) -> set[int]:
    """修复轮 F2：整封原文抽出的充值时长，须被本封政策的充值档合起来覆盖。认领来源：校验通过的模型充值档；
    模型没给或没通过的条目（含本来就不建的）按其草稿充值天数认领（这些条目本身不建或另行拦下）。返回没人认领的时长。"""
    claimed: set[int] = set()
    for item in plan.items:
        check = found.get(item.draft_index) if item.draft_index is not None else None
        if check is not None and check.tiers_ok and check.tiers:
            claimed |= {r for r, _ in check.tiers}
        else:
            days = _day_value(item, parsed, "recharge_days")
            if days is not None:
                claimed.add(days)
    return recharge_durations(text) - claimed


def _guard(plan: Plan, parsed: Parsed | None, text: str, expansion: Expansion | None) -> Plan:
    scope = other_packages_apply(text)
    tiers = multi_tier(text)
    mismatches = fill_mismatches(plan.items, parsed)
    found = expansion.items if expansion is not None else {}
    any_scope = expansion is not None and expansion.any_scope
    unclaimed = tiers and expansion is not None and bool(_unclaimed(plan, parsed, text, found))
    items = []
    for pos, item in enumerate(plan.items):
        if item.buildable or item.buildable_test:
            check = found.get(item.draft_index) if item.draft_index is not None else None
            check = check or ItemExpansion()
            if scope and not (check.scope_ok and any_scope):
                item = _block(item, OTHER_PACKAGES, "packages", CODE_OTHER_PACKAGES)
            elif tiers and not check.tiers_ok:
                item = _block(item, MULTI_TIER, "recharge_days", CODE_MULTI_TIER)
            elif check.block is not None:
                code = CODE_MULTI_TIER if "多档充值" in check.block else CODE_OTHER_PACKAGES
                code = CODE_NON_GIFT if check.block == EXPAND_NON_GIFT else code
                item = _block(item, check.block, "recharge_days" if code == CODE_MULTI_TIER else "packages", code)
            elif unclaimed:
                item = _block(item, TIER_UNCLAIMED, "recharge_days", CODE_MULTI_TIER)
            elif check.expect and not _matches(item, check.expect):
                item = _block(item, EXPAND_REPLAN, "packages", CODE_OTHER_PACKAGES)
            elif pos in mismatches:
                name, label = mismatches[pos]
                item = _block(item, FILL_MISMATCH.format(label=label), name, CODE_FILL_MISMATCH)
            elif check.lines:
                kept = [line for line in item.adjustments
                        if not ("packages" in check.expect and line.startswith(ROWS_HINT_PREFIX))]
                item = replace(item, adjustments=tuple(dict.fromkeys((*kept, *check.lines))))
        items.append(item)
    return replace(plan, items=tuple(items))


def blocked_reasons() -> Mapping[str, str]:
    """固定文案清单（归类测试用）。"""
    return {CODE_OTHER_PACKAGES: OTHER_PACKAGES, CODE_MULTI_TIER: MULTI_TIER,
            CODE_FILL_MISMATCH: FILL_MISMATCH.format(label="赠送天数"),
            "scope_manual": SCOPE_MANUAL, "expand_no_history": EXPAND_NO_HISTORY,
            "expand_out_of_bound": EXPAND_OUT_OF_BOUND, "expand_mismatch": EXPAND_MISMATCH,
            "tier_conflict": TIER_CONFLICT, "tier_split": TIER_SPLIT, "tier_mismatch": TIER_MISMATCH,
            "tier_multiplier": TIER_MULTIPLIER, "expand_replan": EXPAND_REPLAN, "listed_missing": LISTED_MISSING,
            "tier_unclaimed": TIER_UNCLAIMED, "expand_excluded": EXPAND_EXCLUDED, "expand_special": EXPAND_SPECIAL,
            CODE_NON_GIFT: EXPAND_NON_GIFT, "tier_item_unclaimed": TIER_ITEM_UNCLAIMED,
            "scope_locate": SCOPE_LOCATE}
