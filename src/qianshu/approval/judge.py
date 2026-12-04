"""「已发送」回复的同意判定：只按关键词，不调 AI（#221 附录 A1，补充排除词见编排者裁定）。"""

import re
import unicodedata
from dataclasses import dataclass
from html.parser import HTMLParser

from ..mail.message import _ATTRIBUTION, _DIVIDER, _REPLY_ORIGINAL_DIVIDER, authored_reply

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


# G628 同意白名单：只认「同意」这一种表达（产品文档 6.1「明确有同意字样」）。第四轮收紧：
# - 称呼只认开头，且其后紧跟分隔符（，,：: 或换行），或先接「好」再接分隔符；称呼形态：单字姓 + 总 / 老师 / 经理、
#   您 / 你 / 大家 / 各位、hi / hello / dear。「请王总同意」不算称呼。
# - 只删白名单标点（，。,.!！~～、）与空白换行；其他任何符号（❌、×、emoji 等）都保留，结果即判不确定。
# - 礼貌尾巴「谢谢」「辛苦（了）」只认在「同意」之后的结尾。
_SALUTATION = re.compile(r"^\s*(?:[\u4e00-\u9fff](?:总|老师|经理)|您|你|大家|各位|hi|hello|dear)好?\s*[,:\n]")
_ALLOWED_MARKS = re.compile(r"[,。.!~、\s]+")
_POLITE_TAIL = re.compile(r"(?:谢谢|辛苦了|辛苦)$")
NOT_ONLY_AGREE = "新写部分除「同意」外还有其他内容，判为不确定"


def _whitelist_core(text: str) -> str:
    flat = unicodedata.normalize("NFKC", text).casefold().strip()  # NFKC：全角，：！～ 转为 ,:!~
    while True:
        stripped = _SALUTATION.sub("", flat, count=1)
        if stripped == flat:
            break
        flat = stripped
    flat = _ALLOWED_MARKS.sub("", flat)
    while flat != AGREE:
        stripped = _POLITE_TAIL.sub("", flat)
        if stripped == flat:
            break
        flat = stripped
    return flat


def judge_text(text: str) -> tuple[bool, str]:
    """新写部分去掉标点、称呼、问候、礼貌尾巴后严格等于「同意」，且不含否定 / 疑问 / 条件说法，才判为同意。"""
    flat = _normalized(text)
    if AGREE not in flat:
        return False, "新写部分没有「同意」"
    for word in NEGATIVES:  # 黑名单保留，作额外拦截
        if word in flat:
            return False, f"新写部分含「{word}」"
    for pattern in CONDITIONALS:
        if pattern.search(flat):
            return False, "新写部分是条件句式，判为不确定"
    if _whitelist_core(text) != AGREE:
        return False, NOT_ONLY_AGREE
    return True, "新写部分只有「同意」"


_BLOCK_TAGS = {"address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "fieldset",
               "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
               "li", "main", "nav", "ol", "p", "pre", "section", "table", "tbody", "td", "tfoot", "th",
               "thead", "tr", "ul"}
_SKIP_TAGS = {"script", "style"}
_HIDDEN_ATTRS = {"alt", "title", "value", "placeholder", "aria-label"}
_CSS_CONTENT = re.compile(r"content\s*:", re.IGNORECASE)
_HTML_DIVIDER = re.compile(r"-{2,}\s*(?:回复的原邮件|转发的原邮件)\s*-{2,}")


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
        self.first_quote: int | None = None  # 第一个顶层 blockquote 开始时 lines 的下标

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
            if not self.quote and self.first_quote is None:
                self.first_quote = len(self.lines) - 1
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


# 0.6.3 J1（astra P1）：可剥的引文头只认客户端真实格式（按 0.6.2 演练 38 封与 s0-8 样本），形如
# 「姓名 <地址>于2026年7月2日 周四15:16写道：」「姓名 <地址> 于2026年7月31日周五 04:09写道:」，
# 以及 s0-8 样本里的「在 2026年10月15日 09:30，姓名<地址> 写道：」。
# 纯文本侧宽松的 _ATTRIBUTION（.+写道:）前缀什么都能吃，不再用于 HTML 剥行。
# 姓名：2～3 个汉字，或 1～2 个英文单词，或不写；不得含审批词。地址必须是 <…@…>。日期、星期、时间写死。
_HEADER_NAME = r"(?P<name>[\u4e00-\u9fff]{2,3}|[A-Za-z]{1,20}(?: [A-Za-z]{1,20})?)"
_HEADER_ADDRESS = r"<[^<>\s@]+@[^<>\s@]+>"
_CLIENT_QUOTE_HEADER = re.compile(
    rf"(?:{_HEADER_NAME} ?)?{_HEADER_ADDRESS} ?于 ?\d{{4}}年\d{{1,2}}月\d{{1,2}}日 ?周[一二三四五六日天] ?"
    r"\d{1,2}:\d{2} ?写道[:：]"
    # s0-8 样本里另一客户端的纯文本格式：「在 2026年10月15日 09:30，姓名<地址> 写道：」（NFKC 后逗号为半角）
    rf"|在 ?\d{{4}}年\d{{1,2}}月\d{{1,2}}日 ?\d{{1,2}}:\d{{2}}[,，] ?(?:{_HEADER_NAME.replace('name', 'name2')} ?)?"
    rf"{_HEADER_ADDRESS} ?写道[:：]")
_HEADER_NAME_DENY = ("同意", "审批", "不", "否", "拒", "驳", "缓", "停", "待", "撤")
_HEADER_NAME_DENY_EN = {"no", "not", "reject", "rejected", "deny", "denied", "hold", "wait", "pending", "pause",
                        "later", "ok", "yes", "agree", "approve", "approved"}


def is_client_quote_header(line: str) -> bool:
    """整行（NFKC 归一、空白折叠为单个空格后）是否为客户端真实格式的引文头，且姓名位不含审批词。"""
    flat = " ".join(unicodedata.normalize("NFKC", line).split())
    match = _CLIENT_QUOTE_HEADER.fullmatch(flat)
    if match is None:
        return False
    name = match.group("name") or match.group("name2") or ""
    if any(word in name for word in _HEADER_NAME_DENY):
        return False
    return not any(word in _HEADER_NAME_DENY_EN for word in name.casefold().split())


def _quote_header_index(parser: _VisibleText) -> int | None:
    """0.6.3：第一个 blockquote 之前紧贴的那行引文头的下标，没有则 None。

    三条同时成立才算：是 blockquote 之前最后一行非空可见文字；与 blockquote 之间没有其他非空可见文字；
    整行是客户端真实格式的引文头（J1：is_client_quote_header，不再用宽松的 _ATTRIBUTION）。
    其他写法一律不剥，交给不一致判定（交人工）。
    """
    if parser.first_quote is None:
        return None
    for index in range(parser.first_quote - 1, -1, -1):
        if not parser.lines[index].strip():
            continue
        return index if is_client_quote_header(parser.lines[index]) else None
    return None


def _plain_header_ok(content: str) -> bool:
    """J1：只有纯文本、没有 HTML 段时，纯文本切分若是在「…写道:」引文头处切开的，该行须是客户端真实格式。

    纯文本切分（mail.message.authored_reply）的 _ATTRIBUTION 是既有行为，不改；这里只在判同意时多一道核对。
    """
    for line in content.strip().splitlines():
        stripped = line.strip()
        if stripped.startswith((">", "＞")) or _REPLY_ORIGINAL_DIVIDER.fullmatch(stripped):
            return True
        if _DIVIDER.fullmatch(stripped):
            return True
        if _ATTRIBUTION.fullmatch(stripped):
            return is_client_quote_header(stripped)
    return True


def _html_authored(content: str) -> str | None:
    """HTML 段引文以外的可见文字（原邮件分隔行之前）。认不准时返回 None。

    分隔行须单独成行、符合「---- 回复的原邮件 ----」格式；含这几个字的其他写法一律切不准。
    既无分隔行也无 blockquote：切不准。
    """
    parser = _VisibleText()
    try:
        parser.feed(content)
        parser.close()
    except (AssertionError, ValueError):
        return None
    if parser.suspicious or parser.skip:
        return None  # 隐藏位置有内容，或 script / style 未闭合（可能吞掉正文与标记）
    header = _quote_header_index(parser)
    kept, marker = [], False
    for index, line in enumerate(parser.lines):
        if index == header:
            continue
        flat = unicodedata.normalize("NFKC", line).strip()
        if _HTML_DIVIDER.fullmatch(flat):
            marker = True
            break
        if "回复的原邮件" in flat or "转发的原邮件" in flat:
            return None
        kept.append(line)
    if not (marker or parser.quoted):
        return None
    return "\n".join(kept)


def _html_matches(authored: str, content: str) -> tuple[bool, str]:
    """HTML 段引文以外的全部可见文字须与纯文本新写部分一致（归一后相等）。"""
    visible = _html_authored(content)
    if visible is None:
        return False, "HTML 段引文边界认不准，交人工"
    if not visible.strip():
        return False, "HTML 段取不出新写文字，交人工"
    if _normalized(visible) != _normalized(authored):
        return False, "HTML 段与纯文本段新写部分不一致，交人工"
    return True, ""


def judge_reply(parts: tuple[tuple[str, str], ...]) -> Verdict:
    """以纯文本段为准切新写部分并按关键词判定；HTML 段做白名单核对（第三轮 B 项）：
    引文以外的全部可见文字须与纯文本新写部分一致。任一段切不准、不一致、含否定 / 疑问 / 条件说法，
    都不算同意。只有 HTML、没有纯文本段时一律切不准（第四轮）。"""
    raw_mentions = any(AGREE in _normalized(content) for _, content in parts)
    if not parts:
        return Verdict(False, "回复没有可读正文", None, raw_mentions)
    plain = [content for kind, content in parts if kind == "text/plain"]
    html = [content for kind, content in parts if kind == "text/html"]
    if not plain:
        # 第四轮：只有 HTML、没有纯文本段的回复一律切不准，交人工（不再走 HTML 严格切分）。
        return Verdict(False, "只有 HTML 段、没有纯文本段，切不准，交人工", None, raw_mentions)
    sources = [("text/plain", content) for content in plain]
    authored = []
    for kind, content in sources:
        text = authored_reply(kind, content, require_separator=True)
        if text is None or (not html and not _plain_header_ok(content)):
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
    return Verdict(True, "新写部分只有「同意」", shown, True, distinct)


def contains_original(authored_parts: tuple[str, ...], original: str) -> bool:
    """新写部分里出现了原申请的整行文字：说明新写部分与原文之间没有分隔，按切不准处理。"""
    flats = [_normalized(text) for text in authored_parts]
    for line in original.splitlines():
        flat = _normalized(line)
        if len(flat) >= _MIN_ORIGINAL_LINE and any(flat in text for text in flats):
            return True
    return False
