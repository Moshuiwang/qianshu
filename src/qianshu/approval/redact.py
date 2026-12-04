"""申请正文出站前只遮邮箱地址（守望者 G635）。

只做确定规则：完整的 local@domain 形态替换为占位符（尖括号里的地址同样替换，尖括号保留）；
地址类字段行（发件人、收件人、抄送、From、To、Cc 等）保留字段名与显示名，只替换地址部分。
不识别人名串、不判边界：正文一字不改（单个「<」不是地址）。
出口不带显示名由事件设计保证：群汇报事件与日志不携带申请正文（见 tests/approval/test_review4.py）。
"""

from __future__ import annotations

import re

EMAIL_MASK = "[邮箱已遮盖]"
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def redact(text: str) -> str:
    return _EMAIL.sub(EMAIL_MASK, text)


redact_quoted_headers = redact
