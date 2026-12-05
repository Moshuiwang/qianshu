"""060 主路的外部端口（Trace #221）。

主路只依赖这里的 Protocol 与数据类；明道云（S-1-2）、存档与汇报（S-1-3）各自实现，
S-1-4 装配。端口抛出的异常一律按「结果未知」或「不建」的保守方向处理，见 flow.py。
"""

from __future__ import annotations

import unicodedata

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum
from typing import Any, Protocol, Union

TEST_PREFIX = "【测试】"


class Mode(str, Enum):
    OFF = "off"
    DRYRUN = "dryrun"
    TEST = "test"
    LIVE = "live"


# ---------- 解析 ----------

@dataclass(frozen=True)
class Parsed:
    """解析结果。drafts 原样交给 MingdaoPort.plan；failure 非空表示整封不建。"""

    drafts: tuple[Any, ...]
    country: str | None = None
    failure: str | None = None
    # 与 drafts 一一对应的原始 (开始, 结束) 日期，取自未经 R1 改写的解析草稿（审核 P1-5）。
    original_dates: tuple[tuple[str | None, str | None], ...] = ()
    # 0.6.4（G684）：整封解析提示（如「解析提示：结构存疑……」），主路写进每条的「自动调整」。
    hints: tuple[str, ...] = ()


class ParserPort(Protocol):
    def parse(self, text: str, today: date) -> Parsed:
        """today 为本次判定的「今天」（G622）：演练档取同意回复发送时刻的 UTC 日期，测试 / 正式档取真实当天。"""


# ---------- 模型补全（0.6.4，G673 / G676） ----------

@dataclass(frozen=True)
class FillRequest:
    """一条不可建条目的补全请求。text 为已遮盖地址的申请原文；fields 为本条现有字段值；missing 为待补字段；
    history 为同公司历史政策的对应字段值（明道云现查）；defaults 为 #225 清单里本公司、本组合的条目。"""

    key: str
    text: str
    fields: Mapping[str, Any]
    missing: tuple[str, ...]
    history: Mapping[str, Any] = None  # type: ignore[assignment]
    defaults: Mapping[str, Any] = None  # type: ignore[assignment]
    candidates: Mapping[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        for name in ("history", "defaults", "candidates"):
            if getattr(self, name) is None:
                object.__setattr__(self, name, {})


@dataclass(frozen=True)
class Filled:
    """补全结果：字段名 → (值, 一句依据)。补不出的字段不出现。"""

    values: Mapping[str, tuple[Any, str]]


class FillPort(Protocol):
    def fill(self, request: FillRequest) -> "Filled | Failed | Unknown":
        """调用模型补全；失败返回 Failed / Unknown（主路按「解析失败、交人工」处理）。"""


# ---------- 明道云（S-1-2） ----------

NEEDS_APPLICANT = "needs_applicant"    # 例：「公司不确定：需申请人补充」
NEEDS_CONFIGURER = "needs_configurer"  # 例：「缺标签：需配置人先建」
# 0.7.0（Trace #251，E-3）：原先落进 other 的原因按处理人归到三个具名类别；other 只作未登记文本的兜底。
RULE_BLOCKED = "rule_blocked"          # 例：「互斥组须为是，交人工确认」「测试档每次至多建 1 张」
NEEDS_REVIEW = "needs_review"          # 例：「平台已有同名记录」「申请含附件 / 图片未解析，交人工」
SYSTEM_ISSUE = "system_issue"          # 例：「存档失败，本批不建」「明道云登录失效，下一轮重试」
OTHER_REASON = "other"
# 群汇报分组文案（feishu.report 未建单消息按此分组；other 显示为「其他」）。
CATEGORY_LABELS: Mapping[str, str] = {
    NEEDS_APPLICANT: "需申请人补充",
    NEEDS_CONFIGURER: "需配置人先建",
    RULE_BLOCKED: "规则不放行，转人工",
    NEEDS_REVIEW: "需人工核对",
    SYSTEM_ISSUE: "运行异常，请守望者核对",
    OTHER_REASON: "其他",
}
CATEGORIES = tuple(CATEGORY_LABELS)
# 0.6.3 F2：明道云侧判定状态与最终采用的原因一侧。
MINGDAO_BUILDABLE, MINGDAO_BLOCKED, MINGDAO_NOT_RUN = "buildable", "blocked", "not_run"
SIDE_PARSE, SIDE_MINGDAO = "parse", "mingdao"


# 0.6.4.1（G690）：R8 类原因由配置人调标签结束日期处理（与 mingdao.flow 的原因文本一致）。
_R8_REASONS = ("R8 标签结束日期早于政策结束", "R8 标签结束日期查不到", "测试档：标签已过期")

# 按顺序取第一个命中的类别（原因文本均为代码里的固定文案，见 tests/approval/test_reason_category.py 的清单）。
# 顺序要点：显式标注（需申请人补充 / 需配置人先建 / R8）最先；申请字段问题先于运行异常，使「……待确认（模型补全未补出，交人工）」
# 仍归申请人；运行异常（含「未确认」「分页不完整」）先于重复类，使「同标签查重未确认」归运行异常。
_CATEGORY_MARKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (NEEDS_APPLICANT, ("需申请人补充",)),
    (NEEDS_CONFIGURER, ("需配置人先建", *_R8_REASONS, "R8 标签结束日期无效")),
    (NEEDS_CONFIGURER, (
        "本国缺", "本公司缺", "本条缺节目包", "本公司在公司表中查不到", "本条资费行查不到或不唯一", "本条公司ID",
        "照抄来源缺字段", "_image 影子版本", "不同用户标签对应同一条记录", "表单未登记资费关联字段", "资费表缺列",
        "资费生效区间无法核对", "资费表公司关联无法核对", "无法核对优惠字段", "模板字段映射不唯一", "为子表",
    )),
    (NEEDS_APPLICANT, (
        "跨国", "国家不明", "跨公司", "与整封不一致", "字段不全或不确定", "待确认", "待核", "须确认具体取值",
        "草稿字段", "草稿缺少", "草稿用户", "草稿政策名称", "草稿开始日期", "草稿日期", "草稿充值", "草稿节目包",
        "草稿取值结构", "缺少优惠字段", "优惠字段", "缺少可核证据", "用户标签为空", "节目包行重复",
        "引文与明确归属声明矛盾", "缺少逐字标签引文",
    )),
    (RULE_BLOCKED, (
        "互斥组", "触发次数", "生效倍数", "多买多送", "政策类型与用户标签不一致", "R1", "R7",
        "测试档每次至多建", "测试档已建过", "测试单名称缺", "测试单日期", "测试单平移基准", "测试单原始起止日期",
        "正式单不得", "正式单名称不得", "演练档不建单", "开始日期调整后晚于结束日期", "尚未经真实回读验证", "组合未验证", "指定升包任务",
    )),
    (SYSTEM_ISSUE, (
        "停写", "存档", "登录失效", "网页只读", "异常", "未确认", "分页不完整", "凭据冲突", "解析上限", "模型补全",
        "建单失败", "建单请求未发出", "建单结果未知", "建单判定", "解析结果", "解析草稿", "解析不完整", "无法读取",
        "校验未完成", "关联列无法核对", "关联单元格格式无效", "关联计数", "官方接口", "请求与拟写入值不一致",
        "标签行数不一致", "公司字段须为关联控件", "清单无效", "网页公式", "档位须为", "表列配置无效",
        "任务审批链接", "待绑定本批存档链接", "私有配置无效", "格式无效",
    )),
    (NEEDS_REVIEW, (
        "平台已有同名", "重名", "同标签", "已处理过", "申请邮件不唯一", "找不到所回复", "申请含附件", "邮件读不出",
        "没有可读正文", "切不准", "没有分隔", "需人工核对", "没有解析出政策", "状态历史", "不满足建单条件", "需人工",
    )),
)


def reason_category(*texts: str | None) -> str:
    """把不建原因归类（G620；0.7.0 增加规则不放行 / 需人工核对 / 运行异常三类）。追问一律走群汇报。"""
    joined = " ".join(text for text in texts if text)
    for category, marks in _CATEGORY_MARKS:
        if any(mark in joined for mark in marks):
            return category
    return OTHER_REASON


@dataclass(frozen=True)
class TagInfo:
    """plan 为每个标签带回的标签行创建时间（UTC）；查不到该标签时 created_at 为 None。"""

    name: str
    created_at: datetime | None

@dataclass(frozen=True)
class PlanItem:
    """plan 对一条草稿的判定。

    - name：将写入的政策名。mode=test 时必须已带「【测试】」前缀，主路会复核，缺前缀即不建。
    - buildable：除「平台已有同名」以外的全部建单条件（字段全确定、R1/R7/R8、入口限制、
      已验证组合、本国前置）是否满足。
    - duplicate：平台已有同名记录。test/live 下 duplicate 即不建；演练回放下它是人工配置的
      对照记录，不算拦截，主路会调 compare_existing。
    - reason_code / reason：不建时的原因码与给人看的原因（buildable=False 时必填）。
    - missing：缺的前置（如「本国缺模板」）。
    - values：拟写入值（字段名 → 值），进演练报告与汇报。
    - payload：交给 create 的不透明数据，主路不读。
    - company：本条公司（演练汇总按公司统计）。
    - tags：本条每个用户标签及其标签行创建时间（G620，演练判「同意时刻能否现查到」）。
    - shift_days / original_start / original_end：仅测试档（G622）。plan 须先用 shift_to_today 把开始、
      结束日期整体平移到 today 起算（时长不变），再对平移后的日期照常判 R1～R8 与入口检查；这里带回
      平移天数与原始起止日期。演练档、正式档不平移，三项均为 None。
    """

    key: str
    name: str
    country: str | None
    policy_type: str | None
    benefit_type: str | None
    values: Mapping[str, Any]
    buildable: bool
    duplicate: bool = False
    reason_code: str | None = None
    reason: str | None = None
    missing: tuple[str, ...] = ()
    payload: Any = None
    company: str | None = None
    tags: tuple[TagInfo, ...] = ()
    shift_days: int | None = None
    original_start: str | None = None
    original_end: str | None = None
    # G626：同一公司已有使用同一标签的政策（记录 ID, 开始日期, 结束日期）。演练 / 测试档 plan 不拦截，
    # 在可建条目上带回；正式档拦截时（原因码以「平台已有同标签政策」开头）也尽量带回。S-1-2 的
    # Buildable.existing_same_tag 与 Skip.existing 都映射到这里。
    existing_same_tag: tuple[tuple[str | None, str | None, str | None], ...] = ()
    # 本条对应 drafts / original_dates 的序号；测试档据此逐条核对平移基准（审核 #4）。
    draft_index: int | None = None
    # 本批存档链接（G610）：主路在登记「已发送」前写入并落台账，重启后回读端口据此还原任务审批链接（S-1-4）。
    approval_url: str | None = None
    # 建单侧给出的「自动调整」（如「互斥组按默认填是」），建成汇报照列（产品文档 6.5、R7）。
    adjustments: tuple[str, ...] = ()
    # 0.6.3 F2：拦截原因分层留痕（只放原因码、字段名，不放原文）。
    # parse_reasons：解析侧 (字段名, issue 码)，校验错误的码为规则号（R5、R8……），待确认字段的码为解析 issue 码；
    # mingdao_status：明道云侧 buildable / blocked / not_run（未运行）；mingdao_reason：明道云侧不建原因；
    # reason_side：最终采用哪一侧的原因（parse / mingdao），可建时为 None。
    parse_reasons: tuple[tuple[str, str], ...] = ()
    mingdao_status: str = MINGDAO_NOT_RUN
    mingdao_reason: str | None = None
    reason_side: str | None = None
    # 0.6.3 F3：测试档口径可建（不查已验证组合清单，其余门禁照查）；buildable=True 时必为 True。
    buildable_test: bool = False


def shift_to_today(start: str, end: str | None, today: date) -> tuple[str, str | None, int]:
    """测试档日期平移（G622）：开始日期平移到 today，结束日期同步平移，时长不变。返回 (新开始, 新结束, 平移天数)。"""
    original = date.fromisoformat(start)
    days = (today - original).days
    shifted_end = None if end is None else (date.fromisoformat(end) + timedelta(days=days)).isoformat()
    return today.isoformat(), shifted_end, days


@dataclass(frozen=True)
class Plan:
    items: tuple[PlanItem, ...]
    country: str | None = None


@dataclass(frozen=True)
class Created:
    record_id: str


@dataclass(frozen=True)
class Failed:
    reason: str


@dataclass(frozen=True)
class Unknown:
    reason: str = ""


@dataclass(frozen=True)
class NotFound:
    pass


@dataclass(frozen=True)
class Match:
    pass


@dataclass(frozen=True)
class Mismatch:
    fields: tuple[str, ...]


@dataclass(frozen=True)
class Deleted:
    pass


@dataclass(frozen=True)
class FieldComparison:
    """对照记录的逐字段比较。status：same（相同）/ different（不同）/ missing（对照记录缺该字段）。"""

    field: str
    status: str
    planned: Any = None
    existing: Any = None


@dataclass(frozen=True)
class Comparison:
    """对照记录。existing_name 为该明道云记录的政策名（配置人最终名，G624）。"""

    record_id: str
    fields: tuple[FieldComparison, ...]
    existing_name: str | None = None


def name_key(name: object) -> str:
    """政策名归一：全半角统一、空白折叠、区分大小写（与 mingdao / trial_order 的 name_key 同口径）。"""
    return " ".join(unicodedata.normalize("NFKC", name).split()) if isinstance(name, str) else ""


CreateResult = Union[Created, Failed, Unknown]
LookupResult = Union[Created, NotFound, Unknown]
ReadbackResult = Union[Match, Mismatch, Failed, Unknown]
DeleteResult = Union[Deleted, Failed, Unknown]
CompareResult = Union[Comparison, NotFound, Failed, Unknown]


class MingdaoPort(Protocol):
    def plan(self, drafts: Sequence[Any], mode: Mode, country: str | None, today: date,
             original_dates: Sequence[tuple[str | None, str | None]] = ()) -> Plan:
        """只读：逐条判可建 / 不建（含按名称查重）。dryrun 下也会调用。

        today 为 R1～R8 的日期基准（G622）：演练档 = 同意回复发送日；测试档 = 真实当天，且先平移日期
        （见 PlanItem.shift_days）；正式档 = 真实当天，不平移。
        original_dates 与 drafts 一一对应，是未经 R1 改写的原始起止日期；测试档必须以本条草稿的原始日期为
        平移基准，平移后再跑 R1～R8，并在 PlanItem.draft_index 写明本条序号。主路逐条核对
        (original_start, original_end) == original_dates[draft_index]，不符即不建。
        """

    def create(self, item: PlanItem, approval_url: str | None) -> CreateResult:
        """建一张「新建」单，只发一次。approval_url：本批存档链接（测试档为【测试】存档链接，G610），主路保证非空。"""

    def lookup(self, item: PlanItem) -> LookupResult:
        """只读：create 结果未知后按名称回读一次。"""

    def readback(self, record_id: str, item: PlanItem) -> ReadbackResult:
        """只读：官方接口逐字段回读。拿不准返回 Failed/Unknown，主路按不一致处理。"""

    def delete_test(self, record_id: str, ledger_name: str) -> DeleteResult:
        """只对测试单调用一次：删除前自行回读名称、记录 ID 与「新建」状态，删后回读「记录不存在」。"""

    def compare_existing(self, item: PlanItem) -> CompareResult:
        """只读：演练回放中对每条调用一次，返回同名命中或其他方式可对照到的明道云记录，逐字段对照，
        并带回该记录的政策名（Comparison.existing_name）；对照不到返回 NotFound。不写。"""


# ---------- 存档（S-1-3） ----------

@dataclass(frozen=True)
class ArchiveBatch:
    application_id: str
    application_text: str
    authored_reply: str
    items: tuple[PlanItem, ...]


@dataclass(frozen=True)
class Link:
    url: str


PublishResult = Union[Link, Failed, Unknown]


class ArchivePort(Protocol):
    def publish(self, batch: ArchiveBatch, test: bool) -> PublishResult: ...


# ---------- 汇报（S-1-3） ----------
# 群消息事件。authored 为回复新写部分原文，脱敏由汇报端口负责。

@dataclass(frozen=True)
class Built:
    """建成。测试单另带日期平移信息，群汇报写「测试单：日期整体平移 N 天」及原始起止日期（G622）。"""

    application_id: str
    name: str
    record_id: str
    test: bool
    authored: str
    shift_days: int | None = None
    original_start: str | None = None
    original_end: str | None = None
    adjustments: tuple[str, ...] = ()


@dataclass(frozen=True)
class NotBuilt:
    """未建原因。application_id 为 None 表示对不上申请；reasons 为 (条目名或「整封」, 原因)。"""

    reply_id: str
    application_id: str | None
    reasons: tuple[tuple[str, str], ...]
    authored: str | None = None
    # 与 reasons 一一对应：取值见 CATEGORIES（needs_applicant / needs_configurer / rule_blocked / needs_review /
    # system_issue / other）。
    categories: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.categories:
            object.__setattr__(self, "categories", tuple(reason_category(r) for _, r in self.reasons))


@dataclass(frozen=True)
class ResultUnknown:
    application_id: str
    name: str
    lookup: str  # 按名称回读一次的结果：found:<记录ID> / not_found / unknown
    authored: str


@dataclass(frozen=True)
class StopWrite:
    """回读不一致或无法完成：已置停写位。test=True 时该测试单保留不删，交守望者核对。"""

    application_id: str
    name: str
    record_id: str
    fields: tuple[str, ...]
    test: bool = False


@dataclass(frozen=True)
class TestDeleteResult:
    __test__ = False  # 不是 pytest 用例类
    name: str
    record_id: str
    outcome: str  # deleted / failed / unknown
    reason: str = ""


@dataclass(frozen=True)
class ArchiveOutcome:
    application_id: str
    test: bool
    outcome: str  # published / failed / unknown
    url: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class NotApproved:
    reply_id: str
    reason: str
    authored: str | None = None


@dataclass(frozen=True)
class ReadFailing:
    since: datetime


@dataclass(frozen=True)
class ReadRecovered:
    since: datetime
    until: datetime


@dataclass(frozen=True)
class MailboxRebuilt:
    folder: str  # 「已发送」/「收件箱」


@dataclass(frozen=True)
class SenderParseFailing:
    """本轮新入索引的头部多数解析不出发件人（0.6.2，G659）：本轮不判同意、不回放，下轮重读。只带计数。"""

    parsed: int
    total: int


@dataclass(frozen=True)
class DailyParseLimit:
    day: str
    limit: int


@dataclass(frozen=True)
class DrillSummary:
    """演练汇总（群里只发这一条）。stats 与 summary.json 同构，见 approval/README.md。"""

    stats: Mapping[str, Any]


@dataclass(frozen=True)
class LoginDown:
    """明道云登录失效且重登一次未成功（审核 #5b）：同意回复不占用，下一轮重试；同一次失效只报一次。"""


@dataclass(frozen=True)
class RoundsFailing:
    """连续若干轮非邮箱类异常（Fable P2）。"""

    count: int


@dataclass(frozen=True)
class RoundsRecovered:
    count: int


Event = Union[Built, NotBuilt, ResultUnknown, StopWrite, TestDeleteResult, ArchiveOutcome,
              NotApproved, ReadFailing, ReadRecovered, MailboxRebuilt, DailyParseLimit, DrillSummary,
              LoginDown, RoundsFailing, RoundsRecovered, SenderParseFailing]


class ReportPort(Protocol):
    def report(self, event: Event) -> None: ...


# ---------- 收信（本包 mailbox.py 提供 IMAP 实现） ----------

class MailReader(Protocol):
    def status(self, folder: str) -> tuple[int, int]:
        """folder 为 "sent" / "inbox"；只读打开，返回 (UIDVALIDITY, UIDNEXT)。"""

    def uids(self, folder: str, first: int) -> list[int]:
        """只读列出 UID 不小于 first 的现有邮件 UID（升序），不用 SEARCH、不改标志（0.6.1，G640）。"""

    def headers(self, folder: str, first: int, last: int) -> list[tuple[int, bytes]]:
        """按 UID 闭区间只取索引头部；区间取自 uids() 列出的一批现有 UID 的首尾。"""

    def body_parts(self, folder: str, uidvalidity: int, uid: int) -> tuple[tuple[str, str], ...]:
        """按 UID 只读取正文文本段。连接层或整箱问题（含 UIDVALIDITY 与索引不符）抛 MailUnavailable，
        整轮重试；单封确定读不出抛其他 MailError，主路按 Message-ID 登记「读不出，交人工」。"""

    def attachments(self, folder: str, uidvalidity: int, uid: int) -> tuple[tuple[str, int], ...]:
        """按 BODYSTRUCTURE 列出解析不了的附件与内嵌业务图片 (类型, 字节数)；签名小图已排除。"""

