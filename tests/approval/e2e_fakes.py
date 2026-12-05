"""S-1-4 端到端替身：合成解析管线、合成 Flow（与 mingdao.flow.Flow 同名方法，没有提交 / 撤回）、合成存档发布、
真实 Reporter + 合成群发送。全部为合成数据，不连任何真实系统。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from approval_fakes import OWNER, T0, Clock, FakeMail

from qianshu.approval import Engine, Ledger
from qianshu.approval.adapters import ArchiveAdapter, ExportParser, MingdaoAdapter, ReportAdapter
from qianshu.config import ApprovalSettings, Config
from qianshu.feishu import archive as A
from qianshu.feishu.report import Reporter
from qianshu.mingdao import create_order as O
from qianshu.mingdao import flow as F

CONFIGURATOR = ("ou_configurator_placeholder", "配置负责人")
ARCHIVE_URL = "https://feishu.cn/docx/SynthArchiveDoc01"
FIELDS = {
    "c_name": {"label": "政策名称", "type": 2, "draft": "policy_name"},
    "c_start": {"label": "开始日期", "type": 2, "draft": "start_date"},
    "c_end": {"label": "结束日期", "type": 2, "draft": "end_date"},
    "c_url": {"label": "任务审批链接", "type": 2, "draft": "approval_url"},
}
# 合成凭据（出口比对登记值）；格式像真值，内容为占位。
SECRETS = {"FEISHU_APP_SECRET": "synthetic-feishu-secret-0001", "MINGDAO_PASSWORD": "synthetic-mingdao-pass-0002"}
COOKIE = "synthetic-session-cookie-0003"
OFFICIAL_TOKEN = "synthetic-official-token-0004"


DEFAULT_CONTENT = "充值 30 天送 3 天"


def policy_block(n: int, tag: str, content: str = DEFAULT_CONTENT) -> str:
    return (f"政策 {n}\n活动周期：2026-06-01 至 2026-06-30\n每个标签的用户数：100\n"
            f"政策内容：{content}\n使用场景：合成场景\n标签名称：{tag}\n")


@dataclass
class Spec:
    name: str
    country: str = "甲国"
    start: str = "2026-06-01"
    end: str = "2026-06-30"
    mutex: str | None = None   # 申请正文写明的互斥组；None 表示没写（建单侧按默认填「是」并记自动调整）
    # 0.6.4：解析侧判为不确定的字段（真实校验下 _precheck 拦）及其候选值。
    uncertain: tuple[str, ...] = ()
    candidates: dict = field(default_factory=dict)
    # 0.8.0（#259 S-1-6）：本条「政策内容」原文（默认单档单包）。
    content: str = DEFAULT_CONTENT


class _Field:
    def __init__(self, value):
        self.value = value
        self.needs_confirmation = False


class _Draft:
    """pipeline 的解析草稿替身：to_dict 给 Flow，source_span / policy_type 给存档。"""

    def __init__(self, index: int, spec: Spec, body: str):
        self.spec = spec
        self.index = index
        start = body.index(f"政策 {index + 1}\n")
        end = body.find("政策 ", start + 1)
        self.source_span = (start, len(body) if end < 0 else end)
        self.policy_type = _Field("定向政策")
        self.start_date = _Field(spec.start)
        self.end_date = _Field(spec.end)
        self.field_results = {"country": _Field(spec.country)}

    def to_dict(self):
        s = self.spec
        data = {"policy_id": f"p{self.index}", "policy_name": {"value": s.name}, "country": s.country,
                "start_date": s.start, "end_date": s.end}
        if s.mutex is not None:
            data["maintain_mutual_exclusion_group"] = s.mutex
        return data


class _Policy:
    def __init__(self, draft):
        self.draft = SimpleNamespace(uncertain_fields=lambda: [], policy_name=_Field(draft.spec.name),
                                     policy_type=_Field("定向政策"), benefit_type=_Field("赠送时长"))
        self.validation = object()

    def parsing_errors(self):
        return []


class FakePipeline:
    """按申请正文里的「政策 N」段落合成草稿；specs 以申请正文为键。"""

    def __init__(self):
        self.specs: dict[str, list[Spec]] = {}
        self.calls = 0
        # True：policies 用真实 pipeline._Policy + 真实校验器（validate_batch，tag_dates={} 与真实装配一致）。
        self.real_validate = False
        # 0.6.4（G684）：替身模型报结构问题（需人工核对全文）时的问题码。
        self.structure_codes: tuple[str, ...] = ()

    def make(self, on_review, today):
        def run(application):
            self.calls += 1
            [specs] = [v for k, v in self.specs.items() if k.strip() == application.text.strip()]
            drafts = _Drafts(_Draft(i, spec, application.text) for i, spec in enumerate(specs))
            drafts.structure_issues = tuple(SimpleNamespace(code=code, policy_ids=["p0"], span=None)
                                            for code in self.structure_codes)
            policies = (_validated(drafts, today) if self.real_validate else tuple(_Policy(d) for d in drafts))
            if self.structure_codes:
                # 与真实 pipeline 同：需人工核对全文时不跑校验。
                policies = tuple(_unvalidated(p) for p in policies)
            on_review(drafts, policies, bool(self.structure_codes))
        return run


class _Drafts(list):
    structure_issues: tuple = ()


def _unvalidated(policy):
    from dataclasses import is_dataclass, replace
    if is_dataclass(policy):
        return replace(policy, validation=None)
    return policy


def _validated(drafts, today):
    """真实校验：与 service.build_engine 的 Pipeline(tag_dates={}, tag_end_checked_downstream=True) 同口径。"""
    from qianshu import pipeline as P
    from qianshu import validate as V
    from dataclasses import replace

    from qianshu.draft import Candidate, DraftField, PackageRow, PolicyDraft, Uncertainty

    policies = []
    for d in drafts:
        s = d.spec
        draft = PolicyDraft(
            policy_name=DraftField(value=s.name), maintain_mutual_exclusion_group=DraftField(value="是"),
            company=DraftField(value="合成公司"), policy_type=DraftField(value="定向政策"),
            start_date=DraftField(value=s.start), end_date=DraftField(value=s.end),
            benefit_type=DraftField(value="赠送时长"), trigger_once=DraftField(value="否"),
            cancel_on_downgrade=DraftField(value="否"), recharge_days=DraftField(value=30),
            gift_days=DraftField(value=3), repeat_bonus=DraftField(value="否"),
            effective_multiplier=DraftField(value=1), user_tags=DraftField(value=[s.name]),
            packages=DraftField(value=[PackageRow(current_package="合成节目包")]),
            user_scope=DraftField(value="合成用户范围"), approval_url=DraftField(), approval_attachments=DraftField())
        for name in s.uncertain:
            options = [Candidate(value=v) for v in s.candidates.get(name, ())]
            draft = replace(draft, **{name: DraftField(uncertainty=Uncertainty(reason="原文未写", candidates=options))})
        policies.append(P._Policy(draft, (), {}))
    # 0.6.3 F1：与真实装配同口径，R8 标签结束日期交给明道云侧（tag_end_checked_downstream=True）。
    results = V.validate_batch([(p.draft, P._facts(p.draft, {}, True)) for p in policies], today=today)
    from dataclasses import replace
    return tuple(replace(p, draft=d, validation=r) for p, (d, r) in zip(policies, results, strict=True))


class _Api:
    def __init__(self, flow):
        self.flow = flow

    def find(self, variant, **kwargs):
        return [rid for rid, cells in self.flow.platform.items() if F.name_key(cells.get("c_name")) == F.name_key(variant)]

    def read(self, record_id):
        return self.flow.records.get(record_id, self.flow.platform.get(record_id, O._MISSING))

    def detail(self, raw, record_id):
        return dict(raw)


class FakeFlow:
    """与 mingdao.flow.Flow 同名的 plan / bind_approval / create / readback / delete_test 与只读查询；
    没有任何提交、撤回方法，访问即记下并失败。"""

    _FORBIDDEN = ("submit", "withdraw", "commit", "revoke", "approve")

    def __init__(self):
        self.config = {"fields": FIELDS, "official": {"search": {"name_control": "c_name"}}}
        self.flow = {}
        self.draft_controls = {"policy_name": "c_name", "start_date": "c_start", "end_date": "c_end",
                               "approval_url": "c_url"}
        self.clock = lambda: datetime.now(UTC).timestamp()
        self.tag_lookup = self._tags
        self.missing: set[str] = set()       # 缺前置的公司
        self.platform: dict[str, dict] = {}  # 平台已有记录（同名查重 / 演练对照）
        self.records: dict[str, dict] = {}   # 本次建出的记录
        self.corrupt: set[str] = set()       # 建单后被改写的控件（回读不一致）
        self.create_result = None
        self.delete_fail = False
        self.calls: list[tuple] = []
        self.forbidden: list[str] = []
        self.tag_ends: list[str] = []
        self.tag_end = "2099-12-31"           # 现查标签表的结束日期
        self.tariff_until: str | None = None  # 资费行生效截止日（None 不查资费）
        self.tariff_dates: list[str] = []
        self.shift_dates = None
        self.login_ok = True
        self.history: dict = {}               # 0.6.4：同公司历史政策的字段取值
        self.defaults: dict = {}              # 0.6.4：#225 清单默认值
        self._next = 0

    def __getattr__(self, name):
        if any(word in name.lower() for word in FakeFlow._FORBIDDEN):
            self.__dict__.setdefault("forbidden", []).append(name)
        raise AttributeError(name)

    def count(self, kind):
        return sum(1 for call in self.calls if call[0] == kind)

    # 只读 ----------------------------------------------------------------
    @contextmanager
    def _client(self):
        yield None

    def _api(self, client):
        return _Api(self)

    def _tags(self, lookup, context, names, end_date):
        self.tag_ends.append(end_date)
        if end_date > self.tag_end:
            raise F.Missing(F.R8_TAG_END_EARLIER)
        return "[]", ((names[0], "2026-01-01 08:00:00"),), ((names[0], self.tag_end),)

    def ready(self):
        """登录有效性（审核 #5b）：login_ok 为 False 时模拟会话失效且重登一次未成功。"""
        self.calls.append(("ready",))
        return self.login_ok

    def _same(self, api, record_id, cell, actual, spec, item):
        return actual == cell["value"]

    def plan(self, export, mode, company):
        today = datetime.fromtimestamp(self.clock(), UTC).date()
        self.calls.append(("plan", mode, company, today))
        results, seen = [], False
        for index, draft in enumerate(export["drafts"]):
            name = draft["policy_name"]["value"]
            name = F.TEST_PREFIX + name if mode == "测试" else name
            if company in self.missing:
                results.append(F.Skip(index, draft["policy_id"], name, "本公司缺该类型历史政策"))
                continue
            start = max(date.fromisoformat(draft["start_date"]), today).isoformat()
            end = draft["end_date"]
            if start > end:
                results.append(F.Skip(index, draft["policy_id"], name, "开始日期调整后晚于结束日期"))
                continue
            try:
                # 与 Flow._plan_one 同序：先换成测试单最终日期，再做依赖生效日的现查（标签、资费）。
                notes = []
                if mode == "测试" and self.shift_dates is not None:
                    start, end = self.shift_dates(index, start, end)
                    # 与 Flow._plan_one 同口径（0.6.4.1）：以开始日现查，R8 不过即标签已过期；再截至最早标签结束日。
                    try:
                        found = self.tag_lookup(None, None, [name], start)
                    except F.Missing as error:
                        raise F.Missing(F.TEST_TAG_EXPIRED if str(error) == F.R8_TAG_END_EARLIER else str(error))
                    cap = min((e for _, e in found[2]), default=None) if len(found) > 2 else None
                    if cap is not None and end > cap:
                        end = cap
                        notes.append(f"测试档平移后按 R8 截至标签结束日 {cap}")
                else:
                    found = self.tag_lookup(None, None, [name], end)
                if self.tariff_until is not None:
                    self.tariff_dates.append(start)
                    if start > self.tariff_until:
                        raise F.Missing("本条资费行查不到或不唯一")
            except F.Missing as error:
                results.append(F.Skip(index, draft["policy_id"], name, str(error)))
                continue
            mutex = draft.get("maintain_mutual_exclusion_group")
            mutex = mutex.get("value") if isinstance(mutex, dict) else mutex
            if mutex not in (None, "是"):
                # 与 create_order.order_fields 同口径（R7）：互斥组不是「是」即转人工。
                results.append(F.Skip(index, draft["policy_id"], name, "互斥组须为是，交人工确认"))
                continue
            if self._api(None).find(name):
                results.append(F.Skip(index, draft["policy_id"], name, "平台已有同名记录，未建单"))
                continue
            cells = (("c_name", name), ("c_start", start), ("c_end", end), ("c_url", F.APPROVAL_PENDING))
            item = F.Item(index=index, policy_id=draft["policy_id"], name=name, company=company, mode=mode,
                          controls=tuple({"controlId": c, "type": 2, "value": v} for c, v in cells), preview=(),
                          values={"policy_name": name, "start_date": start, "end_date": end,
                                  "policy_type": "定向政策", "benefit_type": "赠送时长"},
                          approval_control="c_url", tag_created=((name, "2026-01-01 08:00:00"),),
                          tags=(("tag-row", name),), tag_ends=tuple(found[2]) if len(found) > 2 else (),
                          # 与 create_order.order_fields 同口径：正文没写互斥组时按默认填是并记自动调整（R7）。
                          adjustments=(*(() if draft.get("maintain_mutual_exclusion_group") else ("互斥组按默认填是",)),
                                       *notes))
            if mode == "测试" and seen:
                results.append(F.Skip(index, draft["policy_id"], name, "测试档每次至多建 1 张"))
                continue
            seen = True
            results.append(F.Buildable(item))
        return results

    def history_values(self, export, index, company, fields):
        """0.6.4：同公司历史政策取值与 #225 清单默认值（合成）。"""
        self.calls.append(("history", company, tuple(fields)))
        return ({k: v for k, v in self.history.items() if k in fields}, dict(self.defaults))

    bind_approval = F.Flow.bind_approval

    # 写入 ----------------------------------------------------------------
    def create(self, item):
        self.calls.append(("create", item.name, dict((c["controlId"], c["value"]) for c in item.controls)))
        if not item.approval_bound:
            return F.Failed("任务审批链接尚未绑定本批存档，未建单")
        if self.create_result is not None:
            return self.create_result
        self._next += 1
        record_id = f"{self._next:08d}-0000-4000-8000-000000000000"
        stored = {c["controlId"]: c["value"] for c in item.controls}
        for control in self.corrupt:
            stored[control] = "被改写的值"
        self.records[record_id] = stored
        return F.Created(record_id)

    def readback(self, record_id, item):
        self.calls.append(("readback", record_id))
        stored = self.records.get(record_id)
        if stored is None:
            return F.Mismatch(("记录",))
        diffs = tuple(FIELDS[c["controlId"]]["label"] for c in item.controls if stored.get(c["controlId"]) != c["value"])
        return F.Mismatch(diffs) if diffs else F.Match(len(item.controls), ())

    def delete_test(self, record_id, ledger_name):
        self.calls.append(("delete", record_id, ledger_name))
        if not ledger_name.startswith(F.TEST_PREFIX):
            return F.Failed("删除入参无效或名称不是测试单，未删除")
        if self.delete_fail:
            return F.Failed("官方删除被拒（如 50013 无权限），单据保留，不重试")
        self.records.pop(record_id, None)
        return F.Deleted(record_id) if record_id not in self.records else F.Unknown("删除调用成功但回读仍见记录")


class FakePublish:
    def __init__(self):
        self.calls = []
        self.result = A.Link(ARCHIVE_URL)

    def __call__(self, batch, test, *, config, transport=None, sensitive_values=()):
        self.calls.append((batch, test))
        return self.result


@dataclass
class E2E:
    tmp: Path
    mode: str = "live"
    targets: tuple = ()
    live_since: datetime | None = T0 - timedelta(days=1)
    filler: object = None       # 0.6.4 FillPort 替身

    def __post_init__(self):
        self.mail = FakeMail()
        self.pipeline = FakePipeline()
        self.flow = FakeFlow()
        self.publish = FakePublish()
        self.sent: list[str] = []
        self.clock = Clock()
        self.ledger = Ledger(self.tmp / "state.sqlite3")
        self.config = Config({**SECRETS, "MINGDAO_BASE_URL": "https://md.example.invalid"})
        self.reporter = Reporter(self.sent.append, CONFIGURATOR, self.config,
                                 sensitive_values=(COOKIE, OFFICIAL_TOKEN))
        self.flow.clock = lambda: self.clock().timestamp()

    @property
    def settings(self):
        return ApprovalSettings(mode=self.mode, owner_address=OWNER, targets=tuple(self.targets),
                                live_since=self.live_since, state_path=self.tmp / "state.sqlite3",
                                drill_dir=self.tmp / "drill")

    def engine(self) -> Engine:
        archive = ArchiveAdapter(self.config, sensitive_values=(COOKIE,), publish=self.publish, now=self.clock)
        return Engine(self.settings, self.ledger, open_mail=self.mail.open, parser=ExportParser(self.pipeline.make),
                      mingdao=MingdaoAdapter(self.flow), archive=archive,
                      reporter=ReportAdapter(self.reporter, lambda rid: f"https://md.example.invalid/row/{rid}",
                                             self.settings.mode),
                      now=self.clock, filler=self.filler)

    def run(self, times=1):
        engine = self.engine()
        for _ in range(times):
            engine.run_once()
        return engine

    def application(self, mid: str, specs: list[Spec], when: datetime = T0, preamble: str = "") -> str:
        text = "合成申请\n" + (preamble + "\n" if preamble else "") + "".join(
            policy_block(i + 1, spec.name, spec.content) for i, spec in enumerate(specs))
        self.pipeline.specs[text] = specs
        self.mail.application(mid, text, when=when)
        return text

    def messages(self, needle: str) -> list[str]:
        return [text for text in self.sent if needle in text]
