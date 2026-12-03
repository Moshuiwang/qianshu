"""申请正文出站前遮盖转发 / 回复信里的原邮件头（#221 S-0-2 发现，审核 P1-8）。

被回复的邮件多半是配置人转发的「请审批」，正文里嵌着整段原邮件头（发件人、收件人、抄送名单等）。
解析、存档、汇报使用的申请正文都先过这里：
- 头块从任一地址类字段行起（发件人、收件人、抄送、密送、回复至及英文对应；冒号式「抄送：…」或表格式
  「| 抄送 | … |」），到空行或表格结束为止。
- 头块内：地址类字段整格遮盖；主题、时间类字段保留；其余行（折行续行、只剩显示名的行、无法识别的行）
  一律整行遮盖——边界确定不了时宁可多遮。
- 全文任意位置的邮箱地址遮盖。
"""

from __future__ import annotations

import re

MASK = "[已遮盖]"
EMAIL_MASK = "[邮箱已遮盖]"
_QUOTE = r"[>＞\s]*"
_ADDRESS_FIELDS = r"发件人|收件人|抄送|密送|回复至|发信人|收信人|from|to|cc|bcc|reply-to"
_KEEP_FIELDS = r"发送时间|日期|时间|主题|sent|date|subject"
_COLON_ADDRESS = re.compile(rf"^({_QUOTE}(?:{_ADDRESS_FIELDS})\s*[:：])", re.I)
_TABLE_ADDRESS = re.compile(rf"^({_QUOTE}\|\s*(?:{_ADDRESS_FIELDS})\s*\|)", re.I)
_KEEP = re.compile(rf"^{_QUOTE}(?:\|\s*)?(?:{_KEEP_FIELDS})\s*(?:[:：]|\|)", re.I)
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact_quoted_headers(text: str) -> str:
    out = []
    in_block = table = False
    for line in text.splitlines():
        colon = _COLON_ADDRESS.match(line)
        cell = _TABLE_ADDRESS.match(line)
        if colon or cell:
            in_block, table = True, bool(cell)
            out.append(f"{cell[1]} {MASK} |" if cell else f"{colon[1]} {MASK}")
            continue
        if in_block:
            stripped = line.strip().lstrip(">＞").strip()
            if not stripped or (table and not stripped.startswith("|")):
                in_block = table = False
                out.append(line)
                continue
            out.append(line if _KEEP.match(line) else MASK)
            continue
        out.append(line)
    return _EMAIL.sub(EMAIL_MASK, "\n".join(out))
