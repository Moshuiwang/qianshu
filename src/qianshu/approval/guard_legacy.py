"""首轮（commit e0934106）逐句规则原样保留（PR #266 收口，新旧并集）：guard 用整封文本同时调用，任一命中即拦，
杜绝改口径带来的回退。只供 guard.py 调用，不要单独修改判定。"""

from __future__ import annotations

import re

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


