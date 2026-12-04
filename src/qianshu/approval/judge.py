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
    """新写部分含「同意」且不含否定 / 疑问 / 条件说法，判为同意（产品文档 6.1、AGENTS.md）。

    0.6.3 J1（G673，产品负责人：放宽、尽快跑通）：撤掉 G628 白名单，「同意，请某某协助」这类也算同意；
    同意后附带的文字不改变判定，由人工在提交前核对群汇报里的新写部分。
    """
    flat = _normalized(text)
    if AGREE not in flat:
        return False, "新写部分没有「同意」"
    for word in NEGATIVES:  # 黑名单
        if word in flat:
            return False, f"新写部分含「{word}」"
    for pattern in CONDITIONALS:
        if pattern.search(flat):
            return False, "新写部分是条件句式，判为不确定"
    return True, "新写部分含「同意」"


_BLOCK_TAGS = {"address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset",
               "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
               "li", "main", "nav", "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th",
               "thead", "tr", "ul"}
_SKIP_TAGS = {"script", "style"}
_HIDDEN_ATTRS = {"alt", "title", "value", "placeholder", "aria-label"}
_CSS_CONTENT = re.compile(r"content\s*:", re.IGNORECASE)


class _VisibleText(HTMLParser):
    """HTML 白名单取字（第三轮 B 项）：只收引文以外、确实可见的正文。

    - script / style 内容与注释剔除；id / class / data-* / 陌生标签不拒绝。
    - blockquote 内为引文，不收；blockquote 结束后恢复的正文照收。
    - head / title 里有任何非空白文字（第四轮：不论是否显式 <head>）、style 里出现 CSS `content:`、
      alt / title / value 等属性有非空内容：记为 suspicious（切不准）。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = [""]
        self.skip = 0
        self.quote = 0
        self.hidden = 0
        self.style = 0
        self.quoted = False
        self.suspicious = False

    def _break(self) -> None:
        if self.lines[-1]:
            self.lines.append("")

    def _attrs(self, attrs) -> None:
        if not self.quote and any(name in _HIDDEN_ATTRS and value and value.strip() for name, value in attrs):
            self.suspicious = True

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            self.skip += 1
            self.style += tag == "style"
            return
        if tag in ("head", "title"):
            self.hidden += 1
            return
        self._attrs(attrs)
        if tag == "blockquote":
            self._break()
            self.quote += 1
            self.quoted = True
        elif tag in _BLOCK_TAGS:
            self._break()

    def handle_startendtag(self, tag, attrs):
        self._attrs(attrs)
        if tag in _BLOCK_TAGS:
            self._break()

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            if tag == "style":
                self.style = max(0, self.style - 1)
        elif tag in ("head", "title"):
            self.hidden = max(0, self.hidden - 1)
        elif tag == "blockquote":
            self._break()
            self.quote = max(0, self.quote - 1)
        elif tag in _BLOCK_TAGS:
            self._break()

    def handle_data(self, data):
        if self.skip:
            if self.style and _CSS_CONTENT.search(data):
                self.suspicious = True  # CSS content 可在页面上生成文字
            return
        if self.hidden:
            if data.strip():
                self.suspicious = True
            return
        if not self.quote:
            self.lines[-1] += data


def _html_hidden(content: str) -> bool:
    """HTML 段隐藏位置有内容（head / title 文字、CSS content、alt / title 等属性），或解析不了、
    script / style 未闭合：切不准。只在没有纯文本段、要用 HTML 段切新写部分时检查（G673）。"""
    parser = _VisibleText()
    try:
        parser.feed(content)
        parser.close()
    except (AssertionError, ValueError):
        return True
    return parser.suspicious or bool(parser.skip)


def judge_reply(parts: tuple[tuple[str, str], ...]) -> Verdict:
    """按产品文档 6.1 的关键词规则判定（0.6.3 J1，G673）。

    有纯文本段时只用纯文本段切新写部分；没有纯文本段时才用 HTML 段切，且先做隐藏内容检查。
    任一段切不准不算同意；各段新写部分都含「同意」且不含否定 / 疑问 / 条件说法才判为同意。
    不再做 HTML 与纯文本的一致性比对，也不再要求新写部分只有「同意」。
    """
    raw_mentions = any(AGREE in _normalized(content) for _, content in parts)
    if not parts:
        return Verdict(False, "回复没有可读正文", None, raw_mentions)
    plain = [content for kind, content in parts if kind == "text/plain"]
    html = [content for kind, content in parts if kind == "text/html"]
    if plain:
        sources = [("text/plain", content) for content in plain]
    else:
        if any(_html_hidden(content) for content in html):
            return Verdict(False, "HTML 段隐藏位置有内容，切不准，交人工", None, raw_mentions)
        sources = [("text/html", content) for content in html]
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
