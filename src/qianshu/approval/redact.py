"""申请正文出站前遮盖转发 / 回复信里的原邮件头（#221 S-0-2 发现，审核 P1-8、#6、#11）。

被回复的邮件多半是配置人转发的「请审批」，正文里嵌着整段原邮件头（发件人、收件人、抄送名单等）。
解析、存档、汇报使用的申请正文都先过这里：
- 头块从任一地址类字段行起（发件人、收件人、抄送、密送、回复至及英文对应；冒号式「抄送：…」或表格式
  「| 抄送 | … |」）。
- 头块内：地址类字段整格遮盖；主题、时间类字段保留；地址字段之后的显示名 / 地址续行遮盖。
  单元格换行带来的空行不结束头块：下一个非空行仍是头块字段，或（紧跟地址字段时）像显示名，就延续。
- 头块内出现既不是字段、也认不出是显示名续行的行，或地址字段的值不像地址 / 显示名（如「From: 2026-01-01 …」）：
  照样遮盖，并把整封标为「遮盖边界不确定」，由主路交人工，不带残缺正文继续解析。
- 全文任意位置的邮箱地址遮盖。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MASK = "[已遮盖]"
EMAIL_MASK = "[邮箱已遮盖]"
_QUOTE = r"[>＞\s]*"
_ADDRESS_FIELDS = r"发件人|收件人|抄送|密送|回复至|发信人|收信人|from|to|cc|bcc|reply-to"
_KEEP_FIELDS = r"发送时间|日期|时间|主题|sent|date|subject"
_COLON_ADDRESS = re.compile(rf"^({_QUOTE}(?:{_ADDRESS_FIELDS})\s*[:：])(.*)$", re.I)
_TABLE_ADDRESS = re.compile(rf"^({_QUOTE}\|\s*(?:{_ADDRESS_FIELDS})\s*\|)(.*)$", re.I)
_KEEP = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:{_KEEP_FIELDS})\s*(?:[:：]|\|)", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_DATE = re.compile(r"\d{4}\s*[-/年.]\s*\d{1,2}")
_SENTENCE = re.compile(r"[。！？!?]")


@dataclass(frozen=True)
class Redacted:
    text: str
    uncertain: bool


def _name_like(value: str) -> bool:
    """像地址或显示名列表：含邮箱 / 尖括号，或较短、不含日期与句子标点、不像字段行。"""
    value = value.strip().strip("|").strip()
    if not value:
        return True
    if "@" in value or "<" in value:
        return True
    return (len(value) <= 60 and not _DATE.search(value) and not _SENTENCE.search(value)
            and ":" not in value and "：" not in value)


def _field(line: str) -> bool:
    return bool(_COLON_ADDRESS.match(line) or _TABLE_ADDRESS.match(line) or _KEEP.match(line))


def redact(text: str) -> Redacted:
    lines = text.splitlines()
    out: list[str] = []
    in_block = table = expect_names = uncertain = False
    for index, line in enumerate(lines):
        colon = _COLON_ADDRESS.match(line)
        cell = _TABLE_ADDRESS.match(line)
        if colon or cell:
            match = cell or colon
            if not _name_like(match[2]):
                uncertain = True
            in_block, table, expect_names = True, bool(cell), True
            out.append(f"{match[1]} {MASK} |" if cell else f"{match[1]} {MASK}")
            continue
        if not in_block:
            out.append(line)
            continue
        stripped = line.strip().lstrip(">＞").strip()
        if not stripped:
            # 单元格换行带来的空行：下一个非空行仍是字段，或是一串显示名之后又回到字段，就延续头块。
            # 空行后像显示名、却再也回不到字段（可能是正文）：结束头块并标为边界不确定。
            ahead = [item for item in lines[index + 1:] if item.strip()]
            if ahead and _field(ahead[0]):
                out.append(line)
                continue
            if ahead and expect_names and _name_like(ahead[0].strip().lstrip(">＞")):
                names_then_field = False
                for item in ahead:
                    if _field(item):
                        names_then_field = True
                        break
                    if not _name_like(item.strip().lstrip(">＞")):
                        break
                if names_then_field:
                    out.append(line)
                    continue
                uncertain = True
            in_block = table = expect_names = False
            out.append(line)
            continue
        if table and not stripped.startswith("|"):
            in_block = table = expect_names = False
            out.append(line)
            continue
        if _KEEP.match(line):
            expect_names = False
            out.append(line)
            continue
        if not (expect_names and _name_like(stripped)):
            uncertain = True  # 头块里认不出的行：照样遮盖，整封交人工
        out.append(MASK)
    return Redacted(_EMAIL.sub(EMAIL_MASK, "\n".join(out)), uncertain)


def redact_quoted_headers(text: str) -> str:
    return redact(text).text
