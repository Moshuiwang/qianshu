"""申请正文出站前遮盖转发 / 回复信里的原邮件头（#221 S-0-2 发现）。

被回复的邮件多半是配置人转发的「请审批」，正文里嵌着整段原邮件头（发件人、收件人、抄送名单等）。
解析、存档、汇报使用的申请正文都先过这里：
- 原邮件头块：从「发件人 / From」行起，连续的头部字段行；地址类字段（发件人、收件人、抄送、密送、
  回复至及英文对应）整行值遮盖，其折行续行一并遮盖；主题、时间类字段保留。
- 全文任意位置的邮箱地址遮盖。
"""

from __future__ import annotations

import re

MASK = "[已遮盖]"
EMAIL_MASK = "[邮箱已遮盖]"
_QUOTE = r"[>＞\s]*"
_ADDRESS_FIELDS = r"发件人|收件人|抄送|密送|回复至|发信人|收信人|from|to|cc|bcc|reply-to"
_OTHER_FIELDS = r"发送时间|日期|时间|主题|sent|date|subject"
_ADDRESS_LINE = re.compile(rf"^({_QUOTE}(?:{_ADDRESS_FIELDS})\s*[:：]).*$", re.I)
_OTHER_LINE = re.compile(rf"^{_QUOTE}(?:{_OTHER_FIELDS})\s*[:：]", re.I)
_BLOCK_START = re.compile(rf"^{_QUOTE}(?:发件人|发信人|from)\s*[:：]", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact_quoted_headers(text: str) -> str:
    lines = text.splitlines()
    out = []
    in_block = False
    continuing = False
    for line in lines:
        if _BLOCK_START.match(line):
            in_block = True
        if in_block:
            address = _ADDRESS_LINE.match(line)
            if address:
                out.append(f"{address[1]} {MASK}")
                continuing = True
                continue
            if _OTHER_LINE.match(line):
                out.append(line)
                continuing = False
                continue
            if continuing and line.strip() and not line.strip().endswith(("：", ":")) and (
                "@" in line or ";" in line or "；" in line or "<" in line or "," in line or "，" in line
            ):
                out.append(MASK)
                continue
            in_block = continuing = False
        out.append(line)
    return _EMAIL.sub(EMAIL_MASK, "\n".join(out))
