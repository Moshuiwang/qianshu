"""私有投递身份与分拣输入。只从确认的正文段提取分拣材料。"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import NamedTuple

from qianshu.ai import anthropic
from qianshu.config import ConfigError
from qianshu.parse.model import DEFAULT_MODEL, configured_effort

from .message import _ATTRIBUTION, _DIVIDER, _HTMLText, _UNKNOWN_DIVIDER, sender


def _structure_line(line: str) -> str:
    for index, char in enumerate(line):
        if unicodedata.category(char) not in {"Cc", "Cf", "Mn", "Me", "Zs"}:
            return line[index:].rstrip()
    return ""


def has_body(text: str) -> bool:
    return any(_structure_line(line) for line in text.splitlines())


def _is_quote_line(line: str) -> bool:
    following = line[1:2]
    return line.startswith((">", "＞")) and following != "=" and not following.isdigit()


class BodyShape(NamedTuple):
    """仅保存终态白名单所需的结构事实，不保存正文。"""

    groups: int = 0
    sources: int = 0
    supported: bool = False

    def allowed(self):
        return bool(self.supported) and self.groups == self.sources == 1


@dataclass(repr=False)
class MailItem:
    key: str | None
    digest: str | None
    candidate: str | None
    attachments: int | None
    fields: dict = field(repr=False)
    shape: BodyShape = BodyShape()
    length_mismatch: int = 0  # 段长度与 BODYSTRUCTURE 声明不符的段数（G544）

    @property
    def body_missed(self):
        return not self.shape.allowed()


class _StyledHTML(_HTMLText):
    def handle_comment(self, text):
        if has_body(text):
            super().handle_comment(text)

    def handle_starttag(self, tag, attrs):
        if tag in {"link", "style"} or any(key == "style" and not _plain_style(value) for key, value in attrs):
            self.uncertain = True
        super().handle_starttag(tag, attrs)


# 只改字体、颜色、行距、对齐的行内样式按普通段落处理（G549）；能隐藏文字或画出引用竖线、缩进的样式仍按不确定处理。
_PLAIN_STYLE = frozenset({
    "font-family", "font-size", "font-weight", "font-style", "font-variant", "color", "background-color",
    "line-height", "text-align", "text-decoration", "letter-spacing", "word-spacing", "word-break", "word-wrap", "overflow-wrap", "white-space", "vertical-align", "direction",
})
_ZERO_BOX = frozenset({"margin", "margin-top", "margin-bottom", "padding", "padding-top", "padding-bottom"})
_ZERO = re.compile(r"(?:0(?:\.0*)?(?:px|pt|em|rem|%)?\s*)+(?:!important)?", re.IGNORECASE)
_ZERO_SIZE = re.compile(r"[0.]+(?:px|pt|em|rem|%)?\s*(?:!important)?", re.IGNORECASE)


def _plain_style(value):
    for declaration in (value or "").split(";"):
        if not declaration.strip():
            continue
        name, colon, setting = declaration.partition(":")
        name, setting = name.strip().casefold(), setting.strip()
        if not colon or not setting:
            return False
        if name in _ZERO_BOX:
            if not _ZERO.fullmatch(setting):
                return False
        elif name not in _PLAIN_STYLE or any(word in setting.casefold() for word in ("(", "\\", "transparent")):
            return False
        elif name == "font-size" and _ZERO_SIZE.fullmatch(setting):
            return False
    return True


# 转发、回复头的字段名（G549）。普通「词：」行（称呼、申请字段）不是边界：
# 单独一行发件人字段，或连续两行邮件头字段，才算引用边界。
_SENDER_FIELD = re.compile(r"(?:from|发件人|寄件者)\s*[:：]", re.IGNORECASE)
_HEADER_NAME = re.compile(
    r"(?:from|sent|date|to|cc|subject|reply-to|发件人|寄件者|发送时间|发送日期|收件人|抄送|主题)\s*[:：]",
    re.IGNORECASE)


def _header_block(structure, index):
    line = structure[index]
    if _SENDER_FIELD.match(line):
        return True
    if not _HEADER_NAME.match(line):
        return False
    following = next((item for item in structure[index + 1:] if item), "")
    return bool(_HEADER_NAME.match(following))


def _opens_boundary(structure, index):
    line = structure[index]
    return bool(_DIVIDER.fullmatch(line) or _ATTRIBUTION.fullmatch(line)
                or _UNKNOWN_DIVIDER.match(line) or _header_block(structure, index))


def _triage_reply(kind, content):
    structured_quote = False
    if kind == "text/html":
        parser = _StyledHTML(authored_only=True)
        parser.feed(content)
        parser.close()
        tail_has_body = has_body("".join(parser.tail))
        if parser.uncertain or parser.excluded or tail_has_body:
            text = [_structure_line(line) for line in parser.get_text().splitlines()]
            open_boundary = any(_opens_boundary(text, index) for index in range(len(text)))
            return "", bool(open_boundary or parser.excluded or tail_has_body)
        content = parser.get_text()
        structured_quote = parser.structured_quote

    lines = content.splitlines()
    structure = [_structure_line(line) for line in lines]
    while structure and not structure[-1]:
        structure.pop()

    def retained(end):
        if not any(structure[:end]):
            return ""
        return "\n".join(lines[:end]).strip()

    for index, stripped in enumerate(structure):
        if _is_quote_line(stripped):
            return "", any(_opens_boundary(structure, later) for later in range(index + 1, len(structure)))
        if _DIVIDER.fullmatch(stripped) or _ATTRIBUTION.fullmatch(stripped):
            offset = index + 1
            while offset < len(structure) and (not structure[offset] or _DIVIDER.fullmatch(structure[offset])):
                offset += 1
            quoted = structure[offset:]
            if (quoted or structured_quote) and all(_is_quote_line(item) for item in quoted):
                return retained(index), True
            return "", True
        if _UNKNOWN_DIVIDER.match(stripped) or _header_block(structure, index):
            return "", True
    return retained(len(structure)), False


def triage_fields(msg, selected, preferred):
    address = sender(msg)
    display = domain = ""
    if address:
        parsed = msg["From"].addresses[0]
        domain = parsed.domain
        display = parsed.display_name if "@" not in parsed.display_name else ""
    subjects = msg.get_all("Subject", [])
    subject = str(subjects[0]) if len(subjects) == 1 and not subjects[0].defects else ""
    confirmed = []
    for kind, content in selected:
        if kind != preferred:
            continue
        text, boundary = _triage_reply(kind, content)
        if text:
            confirmed.append(text)
        if boundary:
            break
    body = "\n".join(confirmed)[:2000]
    return dict(display_name=display, domain=domain, subject=subject, body=body if has_body(body) else "")


def _options(config):
    if (not config.get("ANTHROPIC_API_KEY") or config.get("AI_PLATFORM", "anthropic") != "anthropic"
            or config.get("AI_ACTIVE_PROFILE", "primary") != "primary"
            or config.get("ANTHROPIC_MODEL", DEFAULT_MODEL) != DEFAULT_MODEL):
        raise ConfigError("试运行须使用已登记的主用模型。")
    return dict(api_key=config["ANTHROPIC_API_KEY"], base_url=config.get("ANTHROPIC_BASE_URL"))


def trial_model(config, before_send, on_result):
    return anthropic.streaming_model(**_options(config), model=DEFAULT_MODEL, effort=configured_effort(config),
                                     on_result=on_result, max_retries=0, follow_redirects=False,
                                     before_send=before_send)


def classify(config, item, before_send):
    return anthropic.triage_message(**_options(config), before_send=before_send,
                                    user=json.dumps(item.fields, ensure_ascii=False))



def input_limit(config, model):
    # 同一主通道只读型号说明；请求中没有邮件、提示词或工具材料。
    with anthropic.trial_client(**_options(config)) as client:
        info = client.models.retrieve(model)
    if info.id != model or type(info.max_input_tokens) is not int or info.max_input_tokens <= 0:
        raise ConfigError("无法核定试运行型号的输入费用上界。")
    return info.max_input_tokens
