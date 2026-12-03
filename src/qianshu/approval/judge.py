"""「已发送」回复的同意判定：只按关键词，不调 AI（#221 附录 A1）。"""

import unicodedata
from dataclasses import dataclass

from ..mail.message import authored_reply

AGREE = "同意"
NEGATIVES = ("不同意", "未同意", "没同意", "暂不同意", "不能同意", "无法同意", "同意吗", "是否同意", "同不同意")


@dataclass(frozen=True)
class Verdict:
    approved: bool
    reason: str
    authored: str | None
    mentions_agree: bool = False


def _normalized(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def judge_text(text: str) -> tuple[bool, str]:
    """新写部分含「同意」且不含任一否定 / 疑问说法，才判为同意。"""
    flat = _normalized(text)
    if AGREE not in flat:
        return False, "新写部分没有「同意」"
    for word in NEGATIVES:
        if word in flat:
            return False, f"新写部分含「{word}」"
    return True, "新写部分含「同意」"


def judge_reply(parts: tuple[tuple[str, str], ...]) -> Verdict:
    """对回复的全部正文文本段切新写部分；任一段切不准或为空，都不算同意。"""
    raw_mentions = any(AGREE in _normalized(content) for _, content in parts)
    if not parts:
        return Verdict(False, "回复没有可读正文", None, raw_mentions)
    # 有纯文本段时只按纯文本段判定（与 request_text 的取段顺序一致）；HTML 段是同一内容的另一种排版，
    # 新客户端的 HTML 引文结构无法可靠切分（S-0-2）。没有纯文本段时才看 HTML 段。
    plain = tuple(part for part in parts if part[0] == "text/plain")
    parts = plain or parts
    authored = []
    for kind, content in parts:
        text = authored_reply(kind, content)
        if text is None:
            return Verdict(False, "新写部分切不准，交人工", None, raw_mentions)
        if not text.strip():
            return Verdict(False, "新写部分为空", None, raw_mentions)
        authored.append(text.strip())
    distinct = list(dict.fromkeys(authored))
    shown = next((text for (kind, _), text in zip(parts, authored) if kind == "text/plain"), distinct[0])
    for text in distinct:
        approved, reason = judge_text(text)
        if not approved:
            return Verdict(False, reason, shown, AGREE in _normalized(text))
    return Verdict(True, "新写部分含「同意」", shown, True)
