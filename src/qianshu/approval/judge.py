"""「已发送」回复的同意判定：只按关键词，不调 AI（#221 附录 A1，补充排除词见编排者裁定）。"""

import re
import unicodedata
from dataclasses import dataclass

from ..mail.message import authored_reply

AGREE = "同意"
# 附录 A1 的 9 个词，加编排者裁定补充的 3 个（只会让判为同意的变少）。
NEGATIVES = ("不同意", "未同意", "没同意", "暂不同意", "不能同意", "无法同意", "同意吗", "是否同意", "同不同意",
             "不予同意", "拒绝同意", "不太同意")
# 条件句式：判为不确定，不算同意。
CONDITIONALS = (re.compile(r"待.{0,20}同意"), re.compile(r"如果.{0,30}同意"), re.compile(r"同意后再"))
_MIN_ORIGINAL_LINE = 10


@dataclass(frozen=True)
class Verdict:
    approved: bool
    reason: str
    authored: str | None
    mentions_agree: bool = False
    authored_parts: tuple[str, ...] = ()


def _normalized(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def judge_text(text: str) -> tuple[bool, str]:
    """新写部分含「同意」且不含任一否定 / 疑问说法、不是条件句式，才判为同意。"""
    flat = _normalized(text)
    if AGREE not in flat:
        return False, "新写部分没有「同意」"
    for word in NEGATIVES:
        if word in flat:
            return False, f"新写部分含「{word}」"
    for pattern in CONDITIONALS:
        if pattern.search(flat):
            return False, "新写部分是条件句式，判为不确定"
    return True, "新写部分含「同意」"


def judge_reply(parts: tuple[tuple[str, str], ...]) -> Verdict:
    """全部可见正文段（纯文本与 HTML）一起判定：任一段切不准、为空、含否定 / 疑问 / 条件，或各段不一致，都不算同意。"""
    raw_mentions = any(AGREE in _normalized(content) for _, content in parts)
    if not parts:
        return Verdict(False, "回复没有可读正文", None, raw_mentions)
    authored = []
    for kind, content in parts:
        text = authored_reply(kind, content)
        if text is None:
            return Verdict(False, "新写部分切不准，交人工", None, raw_mentions)
        if not text.strip():
            return Verdict(False, "新写部分为空", None, raw_mentions)
        authored.append(text.strip())
    shown = next((text for (kind, _), text in zip(parts, authored) if kind == "text/plain"), authored[0])
    results = [judge_text(text) for text in dict.fromkeys(authored)]
    denied = next((reason for approved, reason in results if not approved), None)
    if denied is not None:
        if any(approved for approved, _ in results):
            denied = f"各正文段判定不一致（{denied}）"
        return Verdict(False, denied, shown, any(AGREE in _normalized(t) for t in authored),
                       tuple(dict.fromkeys(authored)))
    return Verdict(True, "新写部分含「同意」", shown, True, tuple(dict.fromkeys(authored)))


def contains_original(authored_parts: tuple[str, ...], original: str) -> bool:
    """新写部分里出现了原申请的整行文字：说明新写部分与原文之间没有分隔，按切不准处理。"""
    flats = [_normalized(text) for text in authored_parts]
    for line in original.splitlines():
        flat = _normalized(line)
        if len(flat) >= _MIN_ORIGINAL_LINE and any(flat in text for text in flats):
            return True
    return False
