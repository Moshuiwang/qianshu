"""申请正文出站前只遮邮箱地址（守望者 G635）。

只做确定规则：完整的 local@domain 形态（domain 至少一个点，可含非 ASCII 字符）替换为占位符（尖括号里的地址同样替换，尖括号保留）；
地址类字段行（发件人、收件人、抄送、From、To、Cc 等）保留字段名与显示名，只替换地址部分。
不识别人名串、不判边界：正文一字不改（单个「<」不是地址）。
出口不带显示名由事件设计保证：群汇报事件与日志不携带申请正文（见 tests/approval/test_review4.py）。
"""

from __future__ import annotations

import re

EMAIL_MASK = "[邮箱已遮盖]"
# 末轮（astra）：local 与 domain 放宽为「不含空白、<、>、@ 的任意字符」（含重音字母、中文域名），domain 至少一个点。
# 另排除常见分隔标点（中英文逗号句号分号冒号顿号、括号、引号、竖线），避免吞掉紧跟的正文标点与表格边框。
_STOP = r"\s<>@,;:，。；：、！？!?()（）\[\]{}\"'“”‘’|"
# 中文正文与地址之间常不加空格：local 段另排除 CJK 统一汉字、CJK 标点与全角字符；domain 末段（TLD）只认 ASCII 字母
# （至少 2 个，取到最长），前面各段可含非 ASCII。代价：中文 TLD（如 .中国）的地址不遮（README 已知残余）。
_CJK = "\u3400-\u9fff\u3000-\u303f\uff00-\uffef"
_EMAIL = re.compile(rf"[^{_STOP}{_CJK}]+@(?:[^{_STOP}.]+\.)+[A-Za-z]{{2,}}")


def redact(text: str) -> str:
    return _EMAIL.sub(EMAIL_MASK, text)


redact_quoted_headers = redact
