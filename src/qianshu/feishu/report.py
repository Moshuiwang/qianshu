"""060 主路群汇报（Trace #221）。

事件 → 中文群消息；按产品文档 6.5 的表 @ 配置负责人：本批建单结果（正式档）、同意回复无法处理、存档失败或结果未知、
建单结果未知、写错停写；演练汇总、测试单建成结果（写「测试单请人工删除」，G699）、运行提示（解析上限、读邮箱失败与恢复、
编号有效期变化）不 @。
附带的回复新写部分、申请字段与「自动调整」（含模型补全值）先走存档同一套遮盖，再遮手机号与长编号并截断（0.7.0；
0.7.1 起先按 NFKC 归一判定、放宽数字间分隔，未建条目的不建原因也遮号码），
最后整条按完整凭据值做出口比对：命中时能去掉链接的改发降级消息并附一句提示，否则不发；两种情况都记日志。
未建单条目按 approval.ports.reason_category 分组（0.7.0）。
演练（G602）：逐封报告只写私有目录（format_drill_report 返回 Markdown，不发群），群里只发一条演练汇总。
"""

import hashlib
import logging
import re
import unicodedata
from dataclasses import replace
from html import escape
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from .archive import OutletGuard, outlet_guard, redact_text
from .cards import mention

_LOG = logging.getLogger(__name__)

SendResult = Literal["sent", "blocked", "failed", "unknown"]


class NotDelivered(Exception):
    """发送通道确证消息未交出（如尚未发起 HTTP 请求）时抛出；其余异常一律按投递结果未知处理。"""


# 演练汇总只接受以下拦截原因类别；归不进类别的计入 OTHER_REASON，原因细节只写单封私有报告。
BLOCK_REASONS = (
    "字段不全或不确定", "业务规则未通过", "非定向政策", "互斥组为否转人工", "触发次数或生效倍数不符",
    "组合未验证", "本国缺配置", "平台已有同名", "申请内重名", "存档失败或结果未知", "停写中",
    # S-1-4：060 主路新增类别（approval.adapters.block_category 负责归类）。
    "跨国", "公司不确定", "缺标签", "适用条件", "申请含附件", "邮件读不出", "头部读不出", "切不准",
    # 0.8.0（#259 S-1-6）：多包适用、多档充值、补全天数不一致（approval/guard.py）。
    "需人工确认取值",
)
OTHER_REASON = "其他（见单封报告）"


# ---- 事件 ----


@dataclass(frozen=True, kw_only=True)
class BatchNotes:
    """批次附注（G622）：测试单日期平移与规则放宽。shift_days 为 None 表示未平移。"""
    shift_days: int | None = None
    original_start: str = ""
    original_end: str = ""
    adjustments: tuple[str, ...] = ()

@dataclass(frozen=True)
class ItemValues:
    """演练单封报告里的一条政策：拟写入值与只读核对结果。"""
    name: str
    values: tuple[tuple[str, str], ...]
    checks: tuple[tuple[str, str], ...] = ()
    buildable: bool = False
    reason: str = ""


@dataclass(frozen=True)
class DrillReport(BatchNotes):
    """单封演练报告（私有目录，不发群）。reply 为回复新写部分。"""
    country: str
    reply: str
    items: tuple[ItemValues, ...]
    attachments_unresolved: bool = False


@dataclass(frozen=True)
class DrillSummary:
    """演练汇总（群里只发这一条）。只放国家与类型名称、计数，不放人名、原文、记录 ID。
    preface 为档位私有文件 QIANSHU_APPROVAL_DRILL_PREFACE 的原文（部署时的作废说明等），有值时放第一行。"""
    replayed: int
    unmatched: int
    by_country: tuple[tuple[str, int, int], ...]              # (国家, 可建条数, 总条数)
    by_combo: tuple[tuple[str, str, int, int], ...]           # (政策类型, 优惠类型, 可建条数, 总条数)
    block_reasons: tuple[tuple[str, int], ...]                # (拦截原因, 条数)
    cap_reached: bool
    remaining: int
    preface: str = ""
    # 0.6.3 F3：测试档口径可建数（不查已验证组合清单，其余门禁照查）；None 时不显示。
    buildable_test: int | None = None


@dataclass(frozen=True)
class CreatedItem:
    name: str
    url: str
    record_id: str = ""         # 链接命中出口比对时改发记录指纹（审核 #6）


@dataclass(frozen=True)
class Created(BatchNotes):
    items: tuple[CreatedItem, ...]
    archive_url: str = ""
    reply: str = ""             # 回复新写部分（如「同意，请某某协助」），与 Unbuilt 同样遮盖；0.6.4 起 060 主路附上
    approved: bool = False      # 060 主路：固定文案「邮件审批：已判同意」，后接回复新写部分


@dataclass(frozen=True)
class UnbuiltItem:
    name: str
    reason: str


@dataclass(frozen=True)
class Unbuilt(BatchNotes):
    items: tuple[UnbuiltItem, ...]
    reply: str = ""                                   # 回复新写部分（可空）；0.6.4 起 060 主路附上
    fields: tuple[tuple[str, str], ...] = ()          # 需要补充或核对的申请字段（可空）
    approved: bool = False                            # 已判同意时写固定文案，后接回复新写部分
    # 6.5：正式档未建条目、同意回复无法处理、存档失败都 @；只有测试档的逐条不建（测试单建单结果）不 @。
    notify: bool = True


@dataclass(frozen=True)
class ResultUnknown:
    """建单或存档请求已发出但结果未确认：不重发，交人工核对。"""
    stage: str                  # 「建单」「存档」
    name: str = ""
    detail: str = ""


@dataclass(frozen=True)
class WrongWriteHalt:
    name: str
    url: str
    mismatched: tuple[str, ...]
    record_id: str = ""


@dataclass(frozen=True)
class TestOrder(BatchNotes):
    name: str
    created: bool
    url: str = ""
    deleted: bool | None = None   # None：未尝试删除
    reason: str = ""
    record_id: str = ""


@dataclass(frozen=True)
class NotApproved:
    reason: str


@dataclass(frozen=True)
class ReadFailing:
    since: str                  # UTC 时刻文本


@dataclass(frozen=True)
class ReadRecovered:
    since: str
    until: str


@dataclass(frozen=True)
class UidValidityChanged:
    rebuilt: bool = True


@dataclass(frozen=True)
class ParseLimitExceeded:
    day: str                    # UTC 日期
    limit: int = 30


@dataclass(frozen=True)
class LoginDown:
    """明道云登录失效、重登一次未成功：需人处理登录。"""


@dataclass(frozen=True)
class RoundsFailing:
    count: int


@dataclass(frozen=True)
class RoundsRecovered:
    count: int


@dataclass(frozen=True)
class SenderParseFailing:
    parsed: int
    total: int


GroupEvent = (DrillSummary | Created | Unbuilt | ResultUnknown | WrongWriteHalt | TestOrder | NotApproved
              | ReadFailing | ReadRecovered | UidValidityChanged | ParseLimitExceeded | LoginDown | RoundsFailing
              | RoundsRecovered | SenderParseFailing)
# 6.5「@」列：本批建单结果（Created / 正式档 Unbuilt）、同意回复无法处理（NotApproved / 整封 Unbuilt）、
# 存档失败或结果未知（Unbuilt / ResultUnknown(存档)）、建单结果未知、写错停写。
_NEEDS_PERSON = (ResultUnknown, WrongWriteHalt, Created, NotApproved, LoginDown, RoundsFailing)


def needs_person(event) -> bool:
    if isinstance(event, Unbuilt):
        return event.notify
    return isinstance(event, _NEEDS_PERSON)


# ---- 格式化 ----

APPROVED_LINE = "\n邮件审批：已判同意"
OMITTED_ARCHIVE = "（链接含登记凭据，已省略，见台账）"
# 0.7.0：出口比对拦下带链接的消息后改发降级消息时附在末尾的提示（群里此前看不到任何说明）。
DEGRADED_NOTE = ("提示：出口比对命中登记凭据，本条的明道云链接与存档链接未能发出，已改为记录指纹；"
                 "请守望者查运行日志（report_outlet_degraded）。")
TEST_MANUAL_DELETE = "测试单请人工删除"

# ---- 群汇报附带的自由文字：遮手机号与长编号、截断（0.7.0，060 P2 隐私项） ----

NUMBER_MASK = "[号码已遮盖]"
TRUNCATED = "…（已截断）"
REPLY_LIMIT = 300        # 回复新写部分
LINE_LIMIT = 160         # 「自动调整」每行、需补充字段的取值
# 0.7.1（#259）：判定前先按字符做 NFKC 归一（全角数字、字母、横线、空格、括号、点等转半角），只用于定位，
# 替换作用在原文对应片段；数字之间可夹至多 3 个分隔单位（见 _UNIT）。
# 日期保护（审核修复）：只认年份 19xx / 20xx、月 1–12、日 1–31（2026-12-04、2026/12/04、2026.12.04、2026年12月4日；
# 全角写法归一后同口径）；日期前后紧挨「分隔 + 数字」时不保护（如 2026-12-04-0011），除非挨着的也是受保护的日期（日期区间）。
_MONTH = r"(?:0?[1-9]|1[0-2])"
_DAY = r"(?:0?[1-9]|[12]\d|3[01])"
_DATE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?:[-/.]" + _MONTH + r"[-/.]" + _DAY + r"|年" + _MONTH + r"月" + _DAY
                   + r"日?)(?!\d)")
# 一个分隔单位：连续空白（任意长度，算一个）；或一个分隔字符：半角横线、各类 Unicode 横线（含 en/em dash、减号；
# 全角横线归一后为半角）、点、括号、/ , _ · ・ 、 ~ 〜 : 。 ー ─，以及零宽字符。
_UNIT = (r"(?:\s++|[\-\u2010-\u2015\u2212\u2E3A\u2E3B\uFE58\uFE63.()/,_\u00B7\u30FB\u3001~\u301C:\u3002\u30FC\u2500"
         r"\u200B-\u200D\u2060\uFEFF])")
# 手机号与纯数字编号：至少 7 位数字，数字之间可夹至多 3 个分隔单位（宁多遮）。
_NUMBER = re.compile(r"\+?\(?\d(?:" + _UNIT + r"{0,3}\d){6,}")
_GAP_AFTER = re.compile(_UNIT + r"{1,3}(?=\d)")            # 日期之后：分隔 + 数字
_GAP_BEFORE = re.compile(r"\d" + _UNIT + r"{1,3}\Z")      # 日期之前：数字 + 分隔
# 字母数字混合的长编号（客户号、智能卡号等）：一段连续字母数字（可含 _ - /）里有字母且至少 5 位数字。
_CODE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9_\-/]{4,}(?![A-Za-z0-9])")
_NO_FOLD = frozenset("\uFF0C")
_HOLD = "\uE000"   # 已判定片段在归一文本里的占位（非数字、非字母），后续规则不再跨过它


def _normalized(text: str) -> tuple[str, list[int]]:
    """逐字 NFKC 归一；返回归一文本与「归一文本下标 → 原文下标」的对照。"""
    chars: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        # 全角逗号「，」是中文分句标点（如「价格 15000，30 天」），不归一成数字分组用的半角逗号
        folded = char if char in _NO_FOLD else unicodedata.normalize("NFKC", char) or char
        chars.append(folded)
        origin.extend([index] * len(folded))
    return "".join(chars), origin


def _protected_dates(work: str) -> list[tuple[int, int]]:
    """受保护的日期片段：前后挨着「分隔 + 数字」时，只有挨着的也是日期才保护（日期区间）。"""
    dates = [match.span() for match in _DATE.finditer(work)]
    starts = {start for start, _ in dates}
    ends = {end for _, end in dates}
    kept = []
    for start, end in dates:
        after = _GAP_AFTER.match(work, end)
        if after and after.end() not in starts:
            continue
        before = _GAP_BEFORE.search(work, max(0, start - 64), start)
        if before and before.start() + 1 not in ends:
            continue
        kept.append((start, end))
    return kept


def mask_numbers(text: str) -> str:
    """遮盖手机号与长编号；日期保留。判定在 NFKC 归一文本上做，替换作用于原文对应片段。"""
    text = str(text)
    work, origin = _normalized(text)

    def hold(start: int, end: int) -> None:
        nonlocal work
        work = work[:start] + _HOLD * (end - start) + work[end:]

    for span in _protected_dates(work):
        hold(*span)
    spans = [match.span() for match in _NUMBER.finditer(work)]
    for span in spans:
        hold(*span)
    spans += [match.span() for match in _CODE.finditer(work)
              if sum(c.isdigit() for c in match.group(0)) >= 5 and any(c.isalpha() for c in match.group(0))]
    out, cursor = [], 0
    for start, end in sorted((origin[s], origin[e - 1] + 1) for s, e in spans):
        if start < cursor:          # 一个原文字符归一成多字符时，相邻片段可能落在同一原文字符上：并入前一段
            cursor = max(cursor, end)
            continue
        out += [text[cursor:start], NUMBER_MASK]
        cursor = end
    return "".join(out) + text[cursor:]


def free_text(text: str, limit: int) -> str:
    """群汇报附带的自由文字（已走存档遮盖之后）：遮手机号与长编号，再截断到 limit 个字符。"""
    text = mask_numbers(text)
    return text if len(text) <= limit else text[:limit].rstrip() + TRUNCATED


def fingerprint(value: str) -> str:
    """记录指纹：记录 ID（无则链接）的 SHA-256 前 12 位；守望者按台账里的记录 ID 对照。"""
    return "记录指纹 " + hashlib.sha256(value.encode()).hexdigest()[:12]


def without_links(event):
    """审核 #6：链接命中出口比对（如应用 ID 与凭据同值）时的降级事件：链接换成记录指纹，其余照旧（含 @）。
    不支持降级的事件返回 None。"""
    match event:
        case WrongWriteHalt():
            return replace(event, url=fingerprint(event.record_id or event.url))
        case Created():
            return replace(event, items=tuple(CreatedItem(i.name, fingerprint(i.record_id or i.url), i.record_id)
                                              for i in event.items),
                           archive_url=OMITTED_ARCHIVE if event.archive_url else "")
        case TestOrder() if event.url:
            return replace(event, url=fingerprint(event.record_id or event.url))
        case ResultUnknown() if event.detail:
            return replace(event, detail="按名称回读一次的结果含链接，已省略，见台账")
    return None

def _rate(ok, total):
    return f"{ok}/{total}（{round(ok * 100 / total)}%）" if total else "0/0"


def _bullet(lines):
    return "\n".join(f"- {line}" for line in lines)


def _notes(event, clean, bullet="- ", line=lambda text: text):
    lines = []
    if isinstance(event, BatchNotes) and event.shift_days is not None:
        lines.append(f"测试单：日期整体平移 {event.shift_days} 天（原始 {clean(event.original_start)}–{clean(event.original_end)}）")
    if isinstance(event, BatchNotes) and event.adjustments:
        lines.append("自动调整：\n" + "\n".join(bullet + line(clean(a)) for a in event.adjustments))
    return lines


def format_message(event, clean: Callable[[str], str]) -> str:
    """群消息正文（不含 @）。clean 为遮盖函数，作用于申请来源的文字；「自动调整」各行另遮号码并截断。"""
    return "\n".join([_body(event, clean), *_notes(event, clean, line=lambda text: free_text(text, LINE_LIMIT))])


def _unbuilt_lines(items, clean) -> str:
    """未建单条目按不建原因归类分组（approval.ports.reason_category，0.7.0）。
    0.7.1（#259）：不建原因可能夹带申请里的取值，展示时另遮号码（归类仍按原文原因）。"""
    from ..approval.ports import CATEGORIES, CATEGORY_LABELS, reason_category

    groups: dict[str, list] = {}
    for item in items:
        groups.setdefault(reason_category(item.reason), []).append(item)
    return "\n".join(f"【{CATEGORY_LABELS[category]}】\n" + _bullet(f"{clean(i.name)}：{mask_numbers(clean(i.reason))}"
                                                                for i in groups[category])
                     for category in CATEGORIES if category in groups)


def _body(event, clean):
    match event:
        case DrillSummary():
            parts = [event.preface] if event.preface else []
            parts += [f"演练汇总（演练，未写入）：回放 {event.replayed} 封，对应不上 {event.unmatched} 封。"]
            if event.buildable_test is not None:
                parts.append(f"测试档口径可建 {event.buildable_test} 条")
            parts.append("按国家可建率：\n" + (_bullet(
                f"{clean(c)}：{_rate(ok, n)}" for c, ok, n in event.by_country) or "- 无"))
            parts.append("按政策类型 × 优惠类型可建率：\n" + (_bullet(
                f"{clean(p)} × {clean(d)}：{_rate(ok, n)}" for p, d, ok, n in event.by_combo) or "- 无"))
            reasons = {}
            for reason, count in event.block_reasons:
                key = reason if reason in BLOCK_REASONS else OTHER_REASON
                reasons[key] = reasons.get(key, 0) + count
            parts.append("拦截原因：\n" + (_bullet(f"{r}：{n} 条" for r, n in reasons.items()) or "- 无"))
            parts.append(f"已达回放上限，剩余 {event.remaining} 封未回放。" if event.cap_reached
                         else f"未达回放上限，剩余 {event.remaining} 封。")
            return "\n".join(parts)
        case Created():
            text = f"已建单 {len(event.items)} 条（新建状态，待人工提交）：\n" + _bullet(
                f"{clean(i.name)}：{i.url}" for i in event.items)
            text += f"\n本批存档：{event.archive_url}" if event.archive_url else ""
            text += APPROVED_LINE if event.approved else ""
            return text + ("\n回复新写部分：" + free_text(clean(event.reply), REPLY_LIMIT) if event.reply else "")
        case Unbuilt():
            text = f"未建单 {len(event.items)} 条：\n" + _unbuilt_lines(event.items, clean)
            if event.fields:
                text += "\n需补充或核对的字段：\n" + _bullet(
                    f"{clean(k)}：{free_text(clean(v), LINE_LIMIT)}" for k, v in event.fields)
            text += APPROVED_LINE if event.approved else ""
            if event.reply:
                text += "\n回复新写部分：" + free_text(clean(event.reply), REPLY_LIMIT)
            return text
        case ResultUnknown():
            target = f"「{clean(event.name)}」" if event.name else "本批"
            text = f"{target}{clean(event.stage)}结果未知，未重发，请核对明道云与存档后人工处理。"
            return text + (f"\n{clean(event.detail)}" if event.detail else "")
        case WrongWriteHalt():
            return (f"「{clean(event.name)}」回读与写入不一致（{'、'.join(map(clean, event.mismatched))}），"
                    f"已停写：本批余项与后续申请一律不建，请人工核对：{event.url}")
        case TestOrder():
            name = clean(event.name)
            if not event.created:
                return f"测试单「{name}」未建成：{clean(event.reason)}"
            text = f"测试单「{name}」已建：{event.url}"
            if event.deleted is True:
                return text + "；已删除，回读确认记录不存在。"
            if event.deleted is False:
                return text + f"；删除未成功（{clean(event.reason)}），单据保留新建状态，由人工处理。"
            # 0.7.0（G699）：主路不再删除测试单，台账记「待人工删除」；测试单汇报不 @。
            return text + f"；{TEST_MANUAL_DELETE}（机器人不删除，台账记待人工删除）。"
        case NotApproved():
            return f"收到回复，未判为同意，未建单：{clean(event.reason)}"
        case ReadFailing():
            return f"收信邮箱自 {clean(event.since)}（UTC）起连续读取失败已超过 1 小时，恢复后再提示。"
        case ReadRecovered():
            return f"收信邮箱读取已恢复（{clean(event.since)} 至 {clean(event.until)}，UTC）。"
        case UidValidityChanged():
            return ("收信邮箱编号有效期已变化，已只读重建头部索引。" if event.rebuilt
                    else "收信邮箱编号有效期已变化，头部索引重建未完成，暂停处理新回复。")
        case LoginDown():
            return ("明道云登录失效，已重新登录一次仍未恢复：新的同意回复暂不占用、不建单，登录恢复后下一轮自动续上。"
                    "请人工处理明道云登录。")
        case RoundsFailing():
            return f"060 主路已连续 {event.count} 轮运行异常（非邮箱读取），请核对运行日志。"
        case RoundsRecovered():
            return f"060 主路运行已恢复（此前连续 {event.count} 轮异常）。"
        case SenderParseFailing():
            return (f"收信邮箱本轮新读入的头部只有 {event.parsed}/{event.total} 封解析出发件人，疑似头部读取失效："
                    "本轮不判同意、不回放，下一轮重读；持续出现请核对运行日志。")
        case ParseLimitExceeded():
            return f"{clean(event.day)}（UTC）解析次数已达当日上限 {event.limit} 次，今日其余申请暂不解析。"
    raise TypeError("未登记的群汇报事件")


def format_drill_report(report: DrillReport, clean: Callable[[str], str]) -> str:
    """单封演练报告 Markdown，写私有目录，不发群。"""
    lines = ["# 演练报告（演练，未写入）", "", f"- 国家：{clean(report.country)}"]
    if report.attachments_unresolved:
        lines.append("- 附件未解析")
    notes = _notes(report, clean)
    if notes:
        lines += [""] + notes
    lines += ["", "## 回复新写部分", "", clean(report.reply), ""]
    for number, item in enumerate(report.items, 1):
        lines += [f"## 政策 {number}：{clean(item.name)}", "",
                  f"- 判定：{'可建' if item.buildable else '不建：' + clean(item.reason)}", "", "| 字段 | 拟写入值 |",
                  "| --- | --- |"]
        lines += [f"| {clean(k)} | {clean(v).replace('|', '｜').replace(chr(10), ' ')} |" for k, v in item.values]
        if item.checks:
            lines += ["", "只读核对：", ""] + [f"- {clean(k)}：{clean(v)}" for k, v in item.checks]
        lines.append("")
    return "\n".join(lines)


# ---- 发送 ----

class Reporter:
    """announce 复用现有飞书文本发送通道（如 sdk._Transport.announce）。
    遮盖与出口比对都由 config（私有配置）与 sensitive_values（受信登记值，如会话 cookie）在内部构造。"""

    def __init__(self, announce: Callable[[str], object], configurator: tuple[str, str], config,
                 sensitive_values: Sequence[str] = ()):
        if config is None:
            raise ValueError("群汇报须提供私有配置")
        self.announce = announce
        self.configurator = configurator          # (open_id, 显示名)
        self.config = config
        self.sensitive_values = tuple(sensitive_values)
        self.guard: OutletGuard = outlet_guard(config, self.sensitive_values)

    def clean(self, text: str) -> str:
        return redact_text(str(text), config=self.config, sensitive_values=self.sensitive_values)

    def text(self, text: str) -> str:
        """群消息用：先遮盖，再按 cards.mention 的做法转义，来自申请的文字触发不了 @。"""
        return escape(self.clean(text), quote=False)

    def drill_report(self, report: DrillReport) -> str | None:
        """逐封私有报告文本；命中出口比对时返回 None（不写）。"""
        text = format_drill_report(report, self.clean)
        if self.guard.blocked(text):
            _LOG.error("report_outlet_blocked kind=DrillReport")
            return None
        return text

    def _render(self, event) -> str:
        text = format_message(event, self.text)
        return mention(*self.configurator) + " " + text if needs_person(event) else text

    def _link_hits(self, event) -> tuple[str, ...]:
        """降级时哪些链接字段单独就命中出口比对（只返回字段名，不返回值）。"""
        match event:
            case Created():
                links = [("item_url", i.url) for i in event.items] + [("archive_url", event.archive_url)]
            case WrongWriteHalt() | TestOrder():
                links = [("url", event.url)]
            case ResultUnknown():
                links = [("detail", event.detail)]
            case _:
                links = []
        return tuple(dict.fromkeys(name for name, value in links if value and self.guard.blocked(value)))

    def report(self, event: GroupEvent) -> SendResult:
        """返回 unknown 时消息可能已投递，调用方不得补发；failed 只在通道确证未交出（NotDelivered）时返回。"""
        text = self._render(event)
        if self.guard.blocked(text):
            degraded = without_links(event)
            text = self._render(degraded) + "\n" + DEGRADED_NOTE if degraded is not None else text
            if degraded is None or self.guard.blocked(text):
                _LOG.error("report_outlet_blocked kind=%s", type(event).__name__)
                return "blocked"
            # 原因类别：credential_in_link = 某条链接本身含登记凭据值；credential_across_text = 凭据值跨链接与正文拼出。
            hits = self._link_hits(event)
            _LOG.warning("report_outlet_degraded kind=%s reason=%s fields=%s", type(event).__name__,
                         "credential_in_link" if hits else "credential_across_text", ",".join(hits) or "-")
        try:
            self.announce(text)
        except NotDelivered:
            _LOG.error("report_send_failed kind=%s", type(event).__name__)
            return "failed"
        except Exception as exc:
            # 已交给通道：不能证明未投递，按结果未知处理，不重试、不补发。
            _LOG.error("report_send_unknown kind=%s error=%s", type(event).__name__, type(exc).__name__)
            return "unknown"
        return "sent"
