"""申请正文出站前遮盖转发 / 回复信里的原邮件头（#221 S-0-2 发现，审核 P1-8、#6、#11，第三轮 C 项）。

第三轮改为白名单：头块里只有下面三类行能确定地遮盖，其余一律判「遮盖边界不确定」，由主路整封交人工。
1. 字段行：地址类字段（发件人、收件人、抄送、密送、回复至及英文对应；冒号式「抄送：…」或表格式「| 抄送 | … |」）
   整格遮盖，且字段值须为空、含地址 / 尖括号，或是人名串；主题、时间类字段保留。
2. 含邮箱或尖括号的行。
3. 冒号式地址字段之后、不隔空行、由分隔符（；;、，,）隔开的人名串（本行带分隔符，或上一行以分隔符结尾）。
   人名串每段要短，不含数字、冒号与句读。
头块从地址字段行起；空行后若下一个非空行仍是字段行则延续，否则头块结束。以下判不确定：
- 头块内出现以上三类以外的行（含头后不隔空行直接接正文、竖线表格里折行出来的显示名）；
- 地址字段值不像地址或人名串（如「From: 2026-01-01 …」）；
- 地址字段值为空、下一行又是空行（名单可能在空行之后，无法确定边界）。
例外（编排者裁定、G632）：标准顺序（发件人、时间、收件人、[抄送]、主题）且此前字段都已确定遮盖时，主题行收尾，
其后按正文处理；主题后紧接字段 / 地址 / 人名串判不确定；其后正文里再出现像邮件头的行且不在已识别的
分隔线 / 引文之后，判不确定。
全文任意位置的邮箱地址遮盖。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MASK = "[已遮盖]"
EMAIL_MASK = "[邮箱已遮盖]"
_QUOTE = r"[>＞\s]*"
_ADDRESS_FIELDS = r"发件人|收件人|抄送|密送|回复至|发信人|收信人|from|to|cc|bcc|reply-to"
_KEEP_FIELDS = r"发送时间|发送日期|日期|时间|主题|sent|date|subject"
_COLON_ADDRESS = re.compile(rf"^({_QUOTE}(?:{_ADDRESS_FIELDS})\s*[:：])(.*)$", re.I)
_TABLE_ADDRESS = re.compile(rf"^({_QUOTE}\|\s*(?:{_ADDRESS_FIELDS})\s*\|)(.*)$", re.I)
_KEEP = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:{_KEEP_FIELDS})\s*(?:[:：]|\|)", re.I)
_SENDER = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:发件人|发信人|from)\s*(?:[:：]|\|)", re.I)
_TIME = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:发送时间|发送日期|日期|时间|sent|date)\s*(?:[:：]|\|)", re.I)
_RECIPIENT = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:收件人|收信人|to)\s*(?:[:：]|\|)", re.I)
_CC = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:抄送|cc)\s*(?:[:：]|\|)", re.I)
_SUBJECT = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:主题|subject)\s*(?:[:：]|\|)", re.I)
_STANDARD = (("sender", "time", "recipient", "subject"), ("sender", "time", "recipient", "cc", "subject"))
# 正文里像邮件头的行（G632）：地址类字段与发送时间类字段。
_HEADER_LIKE = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:{_ADDRESS_FIELDS}|发送时间|发送日期|sent)\s*(?:[:：]|\|)", re.I)
_DIVIDER_LINE = re.compile(r"-{2,}\s*(?:回复的原邮件|转发的原邮件)\s*-{2,}")
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_SEPARATORS = re.compile(r"[;；、,，]")
_NAME = re.compile(r"[一-鿿·]{1,8}|[A-Za-z][A-Za-z .'\-]{0,39}")


@dataclass(frozen=True)
class Redacted:
    text: str
    uncertain: bool
    # 首个判不确定的结构原因（只作统计 / 排查，不含正文）：
    # field_value / empty_value_blank / resumed_paragraph / non_whitelist_line/after_<上一行类别>
    reason: str | None = None


def _has_address(value: str) -> bool:
    return "@" in value or "<" in value or "＜" in value


def _names(value: str) -> bool:
    """人名串：按分隔符切开后每段都是短名（中文 1～8 字或拉丁字母名），不含数字、冒号与句读。"""
    segments = [segment.strip() for segment in _SEPARATORS.split(value.strip().strip("|").strip())]
    segments = [segment for segment in segments if segment]
    return bool(segments) and all(_NAME.fullmatch(segment) for segment in segments)


def _category(line: str) -> str:
    for name, pattern in (("sender", _SENDER), ("time", _TIME), ("recipient", _RECIPIENT), ("cc", _CC),
                          ("subject", _SUBJECT)):
        if pattern.match(line):
            return name
    return "other"


def _divider(line: str) -> bool:
    """已识别的引文 / 转发起点：分隔线、引文头，或「>」引文行。"""
    from ..mail.message import _ATTRIBUTION, _DIVIDER
    stripped = line.strip()
    return bool(_DIVIDER_LINE.fullmatch(stripped) or _DIVIDER.fullmatch(stripped)
                or _ATTRIBUTION.fullmatch(stripped) or stripped.startswith((">", "＞")))


def _field(line: str) -> bool:
    return bool(_COLON_ADDRESS.match(line) or _TABLE_ADDRESS.match(line) or _KEEP.match(line))


def _resumes(lines: list[str], start: int) -> bool:
    """从 start 起跳过空行，下一段（到空行为止）之后的第一个非空行是字段行。"""
    index = start
    while index < len(lines) and not lines[index].strip():
        index += 1
    while index < len(lines) and lines[index].strip():
        if _field(lines[index]):
            return False  # 本段中途出现字段行：由逐行规则处理
        index += 1
    following = next((item for item in lines[index:] if item.strip()), None)
    return following is not None and _field(following)


def redact(text: str) -> Redacted:
    lines = text.splitlines()
    out: list[str] = []
    in_block = False
    reasons: list[str] = []
    names_may_follow = False  # 上一行是冒号式地址字段或人名续行（未隔空行）
    previous = "address"
    trailing_separator = False
    order: list[str] = []
    block_reasons = 0
    check_next = False  # 标准顺序头块以主题行收尾：检查紧接的下一行
    body_after_subject = False  # 已有头块按主题行收尾，其后为正文
    last_nonblank = ""
    for index, line in enumerate(lines):
        stripped = line.strip().lstrip(">＞").strip()
        if check_next and stripped:
            check_next = False
            if (_field(line) or _has_address(stripped)
                    or (_SEPARATORS.search(stripped) and _names(stripped))):
                reasons.append("after_subject")  # 主题之后紧接字段 / 地址 / 人名串：不是正文
        if body_after_subject and not in_block and stripped and _HEADER_LIKE.match(line) \
                and not _divider(last_nonblank):
            reasons.append("header_in_body")  # 正文里又出现像邮件头的行，且不在已识别的引文 / 转发块里
        if stripped:
            last_nonblank = line
        colon = _COLON_ADDRESS.match(line)
        cell = _TABLE_ADDRESS.match(line)
        if colon or cell:
            match = cell or colon
            value = match[2].strip().rstrip("|").strip() if cell else match[2].strip()
            if value and not (_has_address(value) or _names(value)):
                reasons.append("field_value")
            if not value:
                following = lines[index + 1] if index + 1 < len(lines) else ""
                if not following.strip():
                    reasons.append("empty_value_blank")  # 值为空、下一行又是空行：名单在哪里结束确定不了
            if not in_block:
                order, block_reasons = [], len(reasons)
            order.append(_category(line))
            in_block = True
            names_may_follow = bool(colon) and not cell
            trailing_separator = bool(value) and bool(_SEPARATORS.search(value[-1]))
            out.append(f"{match[1]} {MASK} |" if cell else f"{match[1]} {MASK}")
            previous = "table_address" if cell else "address"
            continue
        if not in_block:
            out.append(line)
            continue
        if not stripped:
            following = next((item for item in lines[index + 1:] if item.strip()), None)
            if following is None or not _field(following):
                in_block = False
                if following is not None and _resumes(lines, index + 1):
                    # 空行后的非字段段落之后又回到字段行：它在头块里（如表格折行的显示名），照样遮盖并判不确定。
                    in_block = True
                    reasons.append("resumed_paragraph")
            names_may_follow = trailing_separator = False
            previous = "blank"
            out.append(line)
            continue
        if _KEEP.match(line):
            names_may_follow = trailing_separator = False
            out.append(line)
            previous = "keep"
            order.append(_category(line))
            if order[-1] == "subject" and tuple(order) in _STANDARD and len(reasons) == block_reasons:
                # 标准顺序（发件人、时间、收件人、[抄送]、主题）且此前字段都已确定遮盖：主题行收尾，其后即正文。
                in_block = False
                check_next = body_after_subject = True
            continue
        if _has_address(stripped):
            out.append(MASK)
            trailing_separator = bool(_SEPARATORS.search(stripped[-1]))
            previous = "address_line"
            continue
        if names_may_follow and (trailing_separator or _SEPARATORS.search(stripped)) and _names(stripped):
            out.append(MASK)
            trailing_separator = bool(_SEPARATORS.search(stripped[-1]))
            previous = "names"
            continue
        # 白名单以外的行：可能是正文，也可能是名单续行。照样遮盖，整封交人工。
        reasons.append(f"non_whitelist_line/after_{previous}")
        out.append(MASK)
    return Redacted(_EMAIL.sub(EMAIL_MASK, "\n".join(out)), bool(reasons), reasons[0] if reasons else None)


def redact_quoted_headers(text: str) -> str:
    return redact(text).text
