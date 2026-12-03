"""「已发送」回复的同意判定：只按关键词，不调 AI（#221 附录 A1，补充排除词见编排者裁定）。"""

import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser

from ..mail.message import authored_reply

AGREE = "同意"
# 附录 A1 的 9 个词，加编排者裁定补充的 3 个（只会让判为同意的变少）。
NEGATIVES = ("不同意", "未同意", "没同意", "暂不同意", "不能同意", "无法同意", "同意吗", "是否同意", "同不同意",
             "不予同意", "拒绝同意", "不太同意")
# 条件句式：判为不确定，不算同意。
CONDITIONALS = (
    re.compile(r"待.{0,20}同意"), re.compile(r"如果.{0,30}同意"), re.compile(r"同意后再"),
    # 审核 #11 泛化：「…后 / 才 / 再 / 先…同意」「同意…前提 / 条件 / 之后 / 以后」「核实 / 确认 / 核对…后 / 再…同意」
    re.compile(r"(?:后|才|再|先).{0,3}同意"), re.compile(r"同意.{0,6}(?:前提|条件|之后|以后)"),
    re.compile(r"(?:核实|确认|核对).{0,8}(?:后|再).{0,4}同意"),
)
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


_QUOTE_SENTINEL = "\ue000引文\ue000"
_HTML_MARKER = re.compile(r"[-—–_=\s]*(?:回复的原邮件|转发的原邮件|" + re.escape(_QUOTE_SENTINEL) + ")")
_BLOCK_TAGS = {"address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset",
               "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
               "li", "main", "nav", "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th",
               "thead", "tr", "ul"}
_SKIP_TAGS = {"script", "style", "head", "title"}


class _VisibleText(HTMLParser):
    """宽松取 HTML 可见文字：不因 id/class/data-*、陌生标签拒绝；忽略 script/style；块级标签断行；
    blockquote 开头插入引文起点标记。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self.skip += 1
        elif tag == "blockquote":
            self.parts.append("\n" + _QUOTE_SENTINEL + "\n")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK_TAGS and tag != "blockquote":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def html_visible_text(content: str) -> str | None:
    parser = _VisibleText()
    try:
        parser.feed(content)
        parser.close()
    except (AssertionError, ValueError):
        return None
    return "".join(parser.parts)


def _html_matches(authored: str, content: str) -> tuple[bool, str]:
    """HTML 段可见文字归一后须以纯文本新写部分开头，其后只隔空白 / 分隔线就是原邮件标记或引文起点。"""
    visible = html_visible_text(content)
    if visible is None or not visible.strip():
        return False, "HTML 段取不出可见文字，交人工"
    flat_html, flat_authored = _normalized(visible), _normalized(authored)
    if not flat_html.startswith(flat_authored):
        return False, "HTML 段与纯文本段新写部分不一致，交人工"
    rest = flat_html[len(flat_authored):]
    if not _HTML_MARKER.match(rest):
        return False, "HTML 段新写部分后未紧接原邮件标记，交人工"
    return True, ""


def judge_reply(parts: tuple[tuple[str, str], ...]) -> Verdict:
    """以纯文本段为准切新写部分并按关键词判定；HTML 段只做「前缀一致」核对（S-0-8 编排者裁定）：
    HTML 可见文字须以纯文本新写部分开头、紧接原邮件标记或引文起点。任一段切不准、不一致、
    含否定 / 疑问 / 条件说法，都不算同意。没有纯文本段时才按 HTML 结构切分。"""
    raw_mentions = any(AGREE in _normalized(content) for _, content in parts)
    if not parts:
        return Verdict(False, "回复没有可读正文", None, raw_mentions)
    plain = [content for kind, content in parts if kind == "text/plain"]
    html = [content for kind, content in parts if kind == "text/html"]
    sources = [("text/plain", content) for content in plain] if plain else [("text/html", c) for c in html]
    authored = []
    for kind, content in sources:
        text = authored_reply(kind, content, require_separator=True)
        if text is None:
            return Verdict(False, "新写部分切不准，交人工", None, raw_mentions)
        if not text.strip():
            return Verdict(False, "新写部分为空", None, raw_mentions)
        authored.append(text.strip())
    distinct = tuple(dict.fromkeys(authored))
    shown = distinct[0]
    mentions = any(AGREE in _normalized(t) for t in distinct)
    if plain:
        for content in html:
            matched = [_html_matches(text, content) for text in distinct]
            if not any(ok for ok, _ in matched):
                return Verdict(False, matched[0][1], shown, mentions, distinct)
    results = [judge_text(text) for text in distinct]
    denied = next((reason for approved, reason in results if not approved), None)
    if denied is not None:
        if any(approved for approved, _ in results):
            denied = f"各正文段判定不一致（{denied}）"
        return Verdict(False, denied, shown, mentions, distinct)
    return Verdict(True, "新写部分含「同意」", shown, True, distinct)


def contains_original(authored_parts: tuple[str, ...], original: str) -> bool:
    """新写部分里出现了原申请的整行文字：说明新写部分与原文之间没有分隔，按切不准处理。"""
    flats = [_normalized(text) for text in authored_parts]
    for line in original.splitlines():
        flat = _normalized(line)
        if len(flat) >= _MIN_ORIGINAL_LINE and any(flat in text for text in flats):
            return True
    return False
