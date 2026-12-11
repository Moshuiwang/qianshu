"""060 新主路的明道云侧（Trace #221 S-1-2）：判定、建单、回读、删测试单。

四个入口都在 `Flow` 上（S-1-1 按此对接）：

- `plan(drafts, mode, company)`：只读。`company` 是申请所指公司的识别名（申请里俗称「国家」，即明道云 / BOSS 的「公司」；
  取解析结果的国家名，按 rules/countries.txt 识别）。逐条给出 `Buildable`（含拟写入值）或 `Skip`（原因）。
- `create(item)`：沿用网页会话建单请求，只发一次；返回 `Created` / `Failed` / `Unknown`。台账由调用方先登记。
- `readback(record_id, item)`：官方接口逐字段回读全部已写字段，工作流回填字段按私有配置排除并计数；
  返回 `Match` / `Mismatch`。拿不准按不一致处理。
- `delete_test(record_id, ledger_name)`：删前回读名称、记录 ID 与状态「新建」（D15 三项；状态历史只作提示，
  只有明确进过「新建」以外的状态才不删），发删除前再回读一次，官方删除只发一次，
  再回读到「记录不存在」才算 `Deleted`；被拒返回 `Failed`（不重试），不确定返回 `Unknown`。

不依赖 X8a/X8b、`config_sha256` 正式授权登记、在途槽、人工移交与销清、断线判序和卡片截止（合同 §6.2）。
建单前置按公司现查（合同 §6.4，G599、G616）：不读 `template.row_id`、`template.country` 和单国公司快照；
公司表、标签表、资费表现有凭据不可读（S-0-5），一律从政策表的同公司历史政策现查与复用。
"""

import http.client
import json
import logging
import time
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from qianshu.mingdao import create_order as O
from qianshu.mingdao import web_read as W
from qianshu.mingdao.offer_fields import WEB_TYPES
from qianshu.parse.benefits import OFFER_FIELD_LABELS

_LOG = logging.getLogger(__name__)

MODES = ("演练", "测试", "正式")
TEST_PREFIX = O._PREFIX
# 0.1.0 X5 录制（2026-11-18）的建单回执外形：`{state:1, data:{resultCode:1, data:{rowid,...}}}`。
# 记录 ID 固定按此路径取，不再读私有配置里的 `create.response_id`（0.1.0 即因该项写成 ["data"] 而未识别）。
RECORD_ID_PATH = ("data", "data", "rowid")
APPROVAL_PENDING = "\0待绑定本批存档链接\0"
# G620：国家名对应多家公司、关键词也区分不开时的固定原因码（不猜、不默认取其中一家）。
UNCERTAIN_COMPANY = "公司不确定：需申请人补充"
NO_WEB = "网页只读客户端不可用"
SAME_TAG = "平台已有同标签政策：需人工确认是否重复"
CROSS_COUNTRY = "跨国或国家不明，整封不建"
PACKAGES_UNCONFIRMED = "节目包读取未确认"
SAME_TAG_UNCONFIRMED = "同标签查重未确认，未建单"
HISTORY_UNPROVEN = "状态历史无法证明未提交"   # 0.6.4.3 起只作提示，不再拦删除；保留常量供台账旧行识别
HISTORY_OTHER = "状态历史显示进过其他状态"
LOGIN_EXPIRED = "明道云网页登录失效，重新登录一次后仍失效，本批不建"
# 0.7.0（#251，G714）：同公司缺同类型「配置完成」历史政策时，借同国他公司同类型最近一条的人员 / 通知字段。
NO_TYPE_HISTORY = "本公司缺该类型历史政策"
FALLBACK_LABELS = ("审批人", "配置人", "通知发送人群", "通知发送人群-错误")   # 只借这 4 个字段（按表单字段名）
OWN_NAME_LABEL = "公司名称-使用"   # 兜底时不照抄，取本公司公司表的值
FALLBACK_BASIS = "同国他公司同类型政策"
FALLBACK_WARNING = "本单人员/通知字段借自同国他公司，提交前请核对审批人、配置人、通知人群"
FALLBACK_OWN_NAME_MISSING = "本公司缺公司名称-使用（同国他公司兜底不照抄，公司表取不到）"
_RELATION = 29
_SUBTABLE = 34


# ---------------------------------------------------------------- 结果类型

@dataclass(frozen=True)
class Item:
    """一条可建政策的拟写入值。`controls` 即建单请求的 receiveControls。"""
    index: int
    policy_id: str
    name: str
    company: str
    mode: str
    controls: tuple
    preview: tuple
    values: dict = field(repr=False)
    approval_control: str = field(repr=False, default="")
    # 每个标签的（全名, 标签行创建时间）。网页 ctime 原串（G620 第 2 条）；替换的 tag_lookup 可给 None。
    tag_created: tuple = ()
    # 本条写入的用户标签（标签行 ID, 写入时的全名），回读逐对核对（审核第 6 项）。
    tags: tuple = ()
    # 演练、测试档同标签命中的现有政策（正式档命中即不建）。
    existing_same_tag: tuple = ()
    # #225「建单时现查 / 必须预配」清单在本公司、本组合下合并后的条目（组合级覆盖公司级）；清单缺失时为空。
    checklist: dict = field(default_factory=dict)
    # create_order.order_fields 给出的「自动调整」（默认值、时长换算、日期顺延等，含「互斥组按默认填是」）；群汇报照列（6.5）。
    adjustments: tuple = ()
    # 现查标签表得到的（全名, 结束日期 YYYY-MM-DD）；替换的 tag_lookup 不提供时为空。
    tag_ends: tuple = ()

    @property
    def is_test(self):
        return self.mode == "测试"

    @property
    def approval_bound(self):
        return all(cell["value"] != APPROVAL_PENDING for cell in self.controls)

    @property
    def written(self):
        """应回读的字段（控件 ID）：全部已写控件。"""
        return tuple(cell["controlId"] for cell in self.controls)


@dataclass(frozen=True)
class Buildable:
    item: Item
    # 演练、测试档同标签命中不拦截（G602 / 编排者裁定），带回现有政策 ((记录 ID, 开始日期, 结束日期), ...) 供对照与续期统计。
    existing_same_tag: tuple = ()


@dataclass(frozen=True)
class Skip:
    index: int
    policy_id: str | None
    name: str | None
    reason: str
    # 同标签查重拦下时带回现有同标签政策：((记录 ID, 开始日期, 结束日期), ...)，日期读不到为 None（G626，供判续期）。
    existing: tuple = ()


class SameTag(O.Stop):
    """同标签查重命中：带回现有政策（记录 ID, 开始日期, 结束日期）。"""

    def __init__(self, existing):
        super().__init__(SAME_TAG)
        self.existing = tuple(existing)


@dataclass(frozen=True)
class Created:
    record_id: str


@dataclass(frozen=True)
class Failed:
    reason: str


@dataclass(frozen=True)
class Unknown:
    reason: str


@dataclass(frozen=True)
class Match:
    checked: int
    excluded: tuple  # 工作流回填、按私有配置排除的字段名


@dataclass(frozen=True)
class Mismatch:
    fields: tuple
    reason: str = "回读与写入值不一致"


@dataclass(frozen=True)
class Deleted:
    record_id: str


class Missing(O.Stop):
    """本公司或本条缺建单前置；原因写「本公司缺 X」或「本条缺 X」。"""


def name_key(name):
    """政策名归一：全半角统一、空白折叠、区分大小写（与 #154 `name_key` 同口径）。"""
    return " ".join(unicodedata.normalize("NFKC", name).split()) if isinstance(name, str) else ""


def name_variants(name):
    """平台查重的精确查询变体：原串、NFKC 归一串、ASCII 全角化串、空白折叠串（审核第二轮第 6 项），去重保序。
    这四种覆盖不到的归一同名写法见 CREATE_ORDER.md「060 flow」查重一条的剩余风险。"""
    folded = name_key(name)
    fullwidth = "".join("\u3000" if c == " " else chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in folded)
    variants = [name, unicodedata.normalize("NFKC", name), fullwidth, folded]
    return list(dict.fromkeys(v for v in variants if O.receipt(v)))


# ---------------------------------------------------------------- 主体

class Flow:
    """060 明道云侧。`config` 为私有建单配置（X5 结构加 `flow` 段，见 CREATE_ORDER.md「060 flow」）。"""

    def __init__(self, config, *, official_token, official_app_id, login_token, options_data,
                 transport=None, connect=http.client.HTTPSConnection, clock=time.time, template_rule=None,
                 tag_lookup=None, web=None, checklist=None, shadow_tags=None, cache=None, login_probe=None):
        self.config = config
        self.flow = config["flow"]
        self.official = (official_token, official_app_id)
        self.login = login_token
        self.options = options_data
        self.transport = transport
        self.connect = connect
        self.clock = clock
        # 表单级照抄来源的现查规则（S-0-5）：同公司 + 同政策类型 + 同优惠类型 + 状态「配置完成」，取创建时间最新 1 条。
        # 可替换：`template_rule(lookup, context, values, controls)` 返回 rowId；返回 None 时再用私有配置按公司登记的兜底。
        self.template_rule = template_rule or latest_same_type_done
        # 标签查找接口：默认按全名现查标签表（网页只读）。
        # 签名 `tag_lookup(lookup, context, names, end_date) -> (已编码的关联单元格, ((全名, 创建时间), ...)[, ((全名, 结束日期), ...)])`，
        # 缺失抛 Missing；第三项为现查到的标签结束日期（主路据此重判 R8），可省略。
        self.tag_lookup = tag_lookup or default_tags
        # 公司、标签、资费三张表的只读客户端：0.10.0 起为官方接口（official_read.OfficialTableReader），不需网页登录；
        # 也可传网页只读客户端（web_read.WebReader，签名相同）。None 时整批不建（「网页只读客户端不可用」）。
        self.web = web
        # 0.10.0：登录有效性检查专用的网页只读客户端（建单仍用网页会话）；None 时退回用 `web` 检查（原行为）。
        self.login_probe = login_probe
        # 0.6.5（G680）：公司、资费、标签三张表的本地缓存（table_cache.TableCache）；None 时每次现查网页（原行为）。
        self.cache = cache
        # #225 清单（结构见 `checklist_items`）；None 时按现查与历史复用规则执行。
        self.checklist = checklist
        # 0.6.4（G686）：#225 影子标签规律（schema qianshu-shadow-tags/N，按公司行 ID 给 pick=base|image）；None 时跳过。
        self.shadow_tags = shadow_tags
        # 测试单最终日期（S-1-4 审核 #2）：`shift_dates(index, start, end) -> (start, end)`；在 order_fields 之后、
        # 任何依赖生效日的现查（标签 R8、资费、同标签查重）之前替换起止日期，拟写入值同用新日期。None 表示不平移。
        self.shift_dates = None
        if web is not None:
            columns = {"company": ("name_cn", "code", "id", "country_id"), "tag": ("name", "end"),
                       "tariff": ("company", "package", "price_plan", "unit", "version", "start", "end")}
            spec = self.flow.get("web")
            O.require(isinstance(spec, dict) and all(
                isinstance(spec.get(t), dict) and isinstance(spec[t].get("columns"), dict)
                and all(O.receipt(spec[t]["columns"].get(c)) for c in cols) for t, cols in columns.items()),
                "网页只读表列配置无效")
        self._check_config()

    # ------------------------------------------------------------ 配置

    def _check_config(self):
        flow = self.flow
        fields = self.config["fields"]
        reason = "flow 私有配置无效"
        O.require(isinstance(flow, dict), reason)
        pairs = flow.get("verified_combinations", [])
        O.require(isinstance(pairs, list) and all(isinstance(p, list) and len(p) == 2 and all(O.receipt(x) for x in p)
                                                  for p in pairs), reason)
        templates = flow.get("templates", {})
        O.require(isinstance(templates, dict) and all(O.receipt(k) and O.uuid_record(v) for k, v in templates.items()),
                  reason)
        names = flow.get("company_names", {})
        O.require(isinstance(names, dict) and all(O.receipt(k) and O.receipt(v) for k, v in names.items()), reason)
        history = flow.get("history")
        O.require(isinstance(history, dict) and all(O.receipt(history.get(k)) for k in
                                                    ("view", "company_name_control", "company_id_control")), reason)
        O.require(history["company_id_control"] in fields, reason)
        # 优惠扩展字段（资费等）不进 X5 草稿映射校验，与 x5_projection 同口径。
        self.draft_controls = O.cell_schema({c: ({k: v for k, v in spec.items() if k != "draft"}
                                                 if spec.get("draft") in OFFER_FIELD_LABELS else spec)
                                             for c, spec in fields.items()}, [])
        O.require(history["company_id_control"] not in self.draft_controls.values(), reason)
        O.require(fields[self.draft_controls["company"]]["type"] == _RELATION, "公司字段须为关联控件")
        fixed = O.fixed_cells(self.config, fields, self.draft_controls)
        # 凡原始字段声明了 draft 的控件（含优惠扩展字段，如资费）都不得被排除出写入或回读（审核第 5 项）。
        declared = {c for c, spec in fields.items() if spec.get("draft") is not None}
        protected = (set(self.draft_controls.values()) | declared | fixed.keys()
                     | {history["company_id_control"]})
        filled = flow.get("workflow_filled", [])
        O.require(isinstance(filled, list) and all(c in fields for c in filled) and not (set(filled) & protected),
                  "工作流回填排除清单无效：不得含草稿、固定或公司ID字段")
        unwritten = flow.get("skip_write", [])
        O.require(isinstance(unwritten, list) and all(c in fields for c in unwritten)
                  and not (set(unwritten) & protected), "不写字段清单无效：不得含草稿、固定或公司ID字段")
        O.require(not any(spec["label"] in WEB_TYPES for spec in fields.values()),
                  "表单含网页公式字段，060 flow 未接入，整体不装配建单")

    def ready(self):
        """登录有效性检查（审核 #5b）：网页只读读一次表结构；401 时 WebReader 会重登一次，仍失效返回 False。
        无网页只读客户端或其他读取异常不算登录失效（交给 plan 照常判不建）。
        0.10.0：三张表改走官方接口后，建单仍用网页会话，登录检查改用 `login_probe`；未给时用 `web`。"""
        probe = self.login_probe if self.login_probe is not None else self.web
        if probe is None:
            return True
        # 0.6.4：每轮（每次 ready）复位重登标志，保证每轮至多重登一次，前一轮失败不影响下一轮再试。
        probe.relogged = False
        try:
            probe.schema(next(iter(probe.tables)))
        except W.LoginExpired:
            return False
        except Exception:
            return True
        return True

    def _client(self):
        options = {} if self.transport is None else {"transport": self.transport}
        return httpx.Client(timeout=httpx.Timeout(O._READ_TIMEOUT, connect=O._CONNECT_TIMEOUT),
                            follow_redirects=False, trust_env=False, **options)

    def _api(self, client):
        return O.Official(self.config["official"], *self.official, client)

    def _request(self):
        spec = {**self.config["create"], "response_id": list(RECORD_ID_PATH)}
        endpoint = spec["endpoint"]
        # 审核 #5a：login_token 可为函数，每次建单前现读会话（与网页只读共用同一 login / relogin），不在启动时固定。
        token = self.login() if callable(self.login) else self.login
        return O.CreateRequest(spec, {"create_endpoint": endpoint}, token, connect=self.connect,
                               app_owner=self.config["official"]["app_id_key"], response_check=check_create_envelope)

    # ------------------------------------------------------------ plan

    def plan(self, drafts, mode, company):
        """只读判定。`drafts` 为整封解析结果（sources、drafts、requires_full_review、structure_issues）。"""
        O.require(mode in MODES, "档位须为 演练 / 测试 / 正式")
        rows = drafts.get("drafts") if isinstance(drafts, dict) else None
        if not isinstance(rows, list) or not rows:
            return []
        if self.web is None:
            # 编排者裁定：无网页只读客户端时整批不建（历史兜底的公司、标签、资费核对都做不全，已删除）。
            return [Skip(i, _policy_id(d), _raw_name(d, mode), NO_WEB) for i, d in enumerate(rows)]
        if not O.receipt(company):
            return [Skip(i, _policy_id(d), _raw_name(d, mode), "公司（国家）不明或跨公司，整封不建") for i, d in enumerate(rows)]
        # 整封先核国家证据：任一条的国家不是「已确定且等于本封」（待确认、候选多国、为空、结构异常）即整封不建。
        if not all(_country_confirmed(draft, company) for draft in rows):
            return [Skip(i, _policy_id(d), _raw_name(d, mode), CROSS_COUNTRY) for i, d in enumerate(rows)]
        names = [name_key(_raw_name(d, mode)) for d in rows]
        results = []
        with self._client() as client:
            lookup = Lookup(self._api(client), self.config, self.web, self.cache)
            lookup.shadow = self.shadow_tags
            for index, draft in enumerate(rows):
                policy_id, name = _policy_id(draft), _raw_name(draft, mode)
                if names[index] and names.count(names[index]) > 1:
                    results.append(Skip(index, policy_id, name, "同一申请内有重名条目，这几条都不建"))
                    continue
                try:
                    item = self._plan_one(lookup, drafts, index, policy_id, mode, company)
                except O.OutletConflict:
                    results.append(Skip(index, policy_id, name, "凭据冲突，未建单"))
                except W.LoginExpired:
                    # 登录失效：重登一次仍失败，本批全部不建（已判可建的也撤回）。
                    return [Skip(i, _policy_id(d), _raw_name(d, mode), LOGIN_EXPIRED) for i, d in enumerate(rows)]
                except O.Stop as error:
                    results.append(Skip(index, policy_id, name, str(error), getattr(error, "existing", ())))
                except Exception:
                    results.append(Skip(index, policy_id, name, "判定时读取或解析未确认，未建单"))
                else:
                    results.append(Buildable(item, item.existing_same_tag))
        if mode == "测试":
            seen = False
            for position, result in enumerate(results):
                if isinstance(result, Buildable):
                    if seen:
                        item = result.item
                        results[position] = Skip(item.index, item.policy_id, item.name, "测试档每次至多建 1 张")
                    seen = True
        return results

    def history_values(self, export, index, company, fields):
        """0.6.4 模型补全的输入（只读）：同公司 + 同政策类型 + 同优惠类型 + 「配置完成」最近一条历史政策里，
        待补字段的显示值；另带 #225 清单本公司本组合的条目。取不到的字段不出现；任何读取问题都返回空。"""
        if self.web is None or not O.receipt(company):
            return {}, {}
        rows = export.get("drafts") if isinstance(export, dict) else None
        draft = rows[index] if isinstance(rows, list) and 0 <= index < len(rows) else {}
        values = {name: (draft.get(name) or {}).get("value") for name in ("company", "policy_type", "benefit_type")}
        if not all(isinstance(v, str) and v for v in values.values()):
            return {}, {}
        controls, flow = self.draft_controls, self.flow
        with self._client() as client:
            lookup = Lookup(self._api(client), self.config, self.web, self.cache)
            context = lookup.company(company, flow.get("company_names", {}).get(company, company), values["company"],
                                     controls["company"], flow["history"])
            defaults = checklist_items(self.checklist, context.company_id, values["policy_type"],
                                       values["benefit_type"])
            template_id = self.template_rule(lookup, context, values, controls)
        row = next((r for r in context.rows if r.get("rowId") == template_id), None) if template_id else None
        found = {}
        for name in fields:
            control = controls.get(name)
            if row is None or control is None or control not in row:
                continue
            value = _text(row.get(control))
            if isinstance(value, str) and value:
                found[name] = value
        return found, defaults

    def history_packages(self, export, index, company, today=None):
        """0.9.0（#270 S-1-1，产品文档 F4.1e）多包展开的历史依据（只读）：同公司 + 同政策类型 + 同优惠类型 + 「配置完成」
        最近一条政策（与照抄来源同一规则 `template_rule`，不用同国他公司兜底）的节目包子表行
        [{"current_package", "gift_package"}]，已去掉专用包（`special_package`）。today 给出时只取判定日（UTC 日期）
        之前创建的政策：演练档为同意回复日，正式档为当天；判定日当天及以后创建的不作依据。
        取不到（无网页只读客户端、草稿缺公司 / 类型、没有同类型历史、子表为空）返回 None；读取出错照常抛出，
        由调用方按查不到处理。只用读方法：公司现查、历史政策列表、子表关联行读取。"""
        if self.web is None or not O.receipt(company):
            return None
        rows = export.get("drafts") if isinstance(export, dict) else None
        draft = rows[index] if isinstance(rows, list) and 0 <= index < len(rows) else {}
        values = {name: (draft.get(name) or {}).get("value") for name in ("company", "policy_type", "benefit_type")}
        if not all(isinstance(v, str) and v for v in values.values()):
            return None
        controls, flow = self.draft_controls, self.flow
        control = controls.get("packages")
        spec = self.config["fields"].get(control) if control else None
        if spec is None:
            return None
        with self._client() as client:
            lookup = Lookup(self._api(client), self.config, self.web, self.cache)
            context = lookup.company(company, flow.get("company_names", {}).get(company, company), values["company"],
                                     controls["company"], flow["history"])
            if today is not None:
                context = replace(context, rows=tuple(row for row in context.rows
                                                      if lookup.created(row).date() < today))
            template_id = self.template_rule(lookup, context, values, controls)
            if template_id is None:
                return None
            relations = lookup.relations(template_id, control)
            # S-1-3（G740）：带出所用历史政策的创建日期（UTC，到日），取自已读到的历史行，不新增读请求。
            source = next((row for row in context.rows if row.get("rowId") == template_id), None)
            try:
                created = lookup.created(source).date().isoformat() if source is not None else None
            except Exception:
                created = None
        found = HistoryRows()
        for row in relations or ():
            current, gift = O.relation_package_names(row, spec, raw=True)
            if current and not special_package(current):
                found.append({"current_package": current, "gift_package": gift})
        found.created = created
        found.scope = platform_scope(row["current_package"] for row in found)
        return found or None

    def _plan_one(self, lookup, export, index, policy_id, mode, company):
        config, fields, controls, flow = self.config, self.config["fields"], self.draft_controls, self.flow
        lookup.notes = []   # 0.6.4（G686）：本条放宽门槛时的选定与依据，并入「自动调整」
        draft, sources, owners = O.order_material(export, policy_id)
        country_result = draft.get("field_results", {}).get("country", {})
        O.require(country_result.get("value") in (None, company), "本条公司（国家）与整封不一致")
        today = datetime.fromtimestamp(self.clock(), UTC).date()
        # R1（开始日期顺延）、R7（互斥组为否转人工）与入口限制（只放定向、触发次数否且倍数 1）都在 order_fields 内。
        values, inactive, adjustments, _, pending = O.order_fields(draft, sources, owners, today, self.options)
        O.require(not pending, "降包用户取消优惠须确认具体取值")
        O.require(values.get("after_offer") != "指定节目包", "指定升包任务的条目暂不建（升包任务表无读权限）")
        if mode == "测试" and self.shift_dates is not None:
            values["start_date"], values["end_date"] = self.shift_dates(index, values["start_date"], values["end_date"])
        if mode == "测试" and not values["policy_name"].startswith(TEST_PREFIX):
            values["policy_name"] = TEST_PREFIX + values["policy_name"]
        # 0.6.4（G673）：已验证组合清单取消，正式档与测试档都不查；私有配置里的 verified_combinations 仍可保留，不再读取。
        O.x5_projection(values, config, inactive)  # 未登记控件的优惠字段在此停下

        # 本公司 / 本条前置：公司、标签、资费经网页只读现查（S-0-6）；照抄来源、节目包、同标签查重取政策表同公司历史。
        context = lookup.company(company, flow.get("company_names", {}).get(company, company), values["company"],
                                 controls["company"], flow["history"])
        merged = checklist_items(self.checklist, context.company_id, values["policy_type"], values["benefit_type"])
        template_id = self.template_rule(lookup, context, values, controls)
        if template_id is None:
            template_id = flow.get("templates", {}).get(company)
        borrowed = False
        if template_id is None:
            # 0.7.0（G714）：同国他公司兜底；同国映射不可靠或同国也没有来源时照旧交人工，原因文本不变。
            template_id = same_country_done(lookup, context, values, controls)
            if template_id is None:
                raise Missing(NO_TYPE_HISTORY)
            borrowed = True
        template = lookup.template_cells(template_id)
        shifted = mode == "测试" and self.shift_dates is not None
        if shifted:
            # 0.6.4.1（G690）：测试档平移后结束日期后移，标签仍按原申请日期建。先以开始日期现查（R8 不过即标签已过期），
            # 再把结束日期截到最早的标签结束日；写入、回读比对与主路 R8 重判都用截断后的值。
            try:
                found = self.tag_lookup(lookup, context, values["user_tags"], values["start_date"])
            except O.Stop as error:
                if str(error) == R8_TAG_END_EARLIER:
                    raise Missing(TEST_TAG_EXPIRED) from None
                raise
        else:
            found = self.tag_lookup(lookup, context, values["user_tags"], values["end_date"])
        tag_cell, tag_created = found[0], found[1]
        chosen = [str(n) for n, _ in tag_created]
        if len(chosen) == len(values["user_tags"]) and chosen != list(values["user_tags"]):
            values["user_tags"] = chosen   # 0.6.4（G686）：选用影子标签时写入与回读都用实际选中的全名
        # 现查到的标签结束日期（审核 #1：主路据此重判 R8）；替换的 tag_lookup 只回两项时为空，主路照旧按 R8 拦。
        tag_ends = tuple(found[2]) if len(found) > 2 else ()
        if shifted and tag_ends:
            cap = min(str(end)[:10] for _, end in tag_ends)
            if cap < values["start_date"]:
                raise Missing(TEST_TAG_EXPIRED)
            if values["end_date"] > cap:
                values["end_date"] = cap
                _note(lookup, f"测试档平移后按 R8 截至标签结束日 {cap}")
        # 同标签查重：政策名取自标签名（G624 Q2），同公司已有政策关联同一标签基本就是重复申请；不依赖名称写法。
        # 只有正式档拦截；演练档同名命中只作对照目标（G602），测试档目标本是历史申请、建后即删，都照常判可建并带回。
        same_tag = lookup.same_tag(context, controls["user_tags"],
                                   [e["sid"] for e in O.decode(tag_cell)] if tag_cell else [],
                                   controls["start_date"], controls["end_date"])
        if same_tag and mode == "正式":
            raise SameTag(same_tag)
        package_cell = lookup.packages(context, controls["packages"], values["packages"])
        tariff_cell = None
        if "tariff" in values:
            control = next((c for c, spec in fields.items() if spec.get("draft") == "tariff"), None)
            O.require(control is not None and fields[control]["type"] == _RELATION, "表单未登记资费关联字段")
            # 资费须按公司关联、包、计划、单位、版本与含开始日的生效区间唯一定位。
            tariff_cell = (control, lookup.web_tariff(context, values["tariff"], values["start_date"]))

        fixed = O.fixed_cells(config, fields, controls)
        approval_control = controls["approval_url"]
        company_id_control = flow["history"]["company_id_control"]
        unwritten = set(flow.get("skip_write", []))
        written, preview = [], []
        for control, spec in fields.items():
            if control in unwritten:
                preview.append((spec["label"], "（不写，不从模板取）"))
                continue
            key = spec.get("draft")
            shown = None
            if control in fixed:
                encoded = fixed[control]
            elif control == company_id_control:
                encoded = shown = O.encode_cell(context.company_id, spec)
            elif control == approval_control:
                # 合同 v1.2（G610）：各档一律由 bind_approval 写入本批存档链接，测试单也不照抄模板链接。
                encoded, shown = APPROVAL_PENDING, "（本批存档链接）"
            elif key == "company":
                encoded, shown = O.encode_cell([{"sid": context.company}], spec), values["company"]
            elif key == "user_tags":
                encoded, shown = tag_cell, values["user_tags"]
            elif key == "packages":
                encoded, shown = package_cell, values["packages"]
            elif tariff_cell is not None and control == tariff_cell[0]:
                encoded, shown = tariff_cell[1], values["tariff"]
            elif key is not None and key in inactive:
                encoded, shown = O.encode_cell(None, spec), None
            elif key is not None and key in values:
                encoded, shown = self._draft_cell(lookup, control, spec, values[key]), values[key]
            elif borrowed and spec["label"] == OWN_NAME_LABEL:
                shown = lookup.own_company_name(context)
                encoded = O.encode_cell(shown, spec)
                _note(lookup, f"{OWN_NAME_LABEL}：{shown}（依据：本公司公司表）")
            elif borrowed and spec["label"] not in FALLBACK_LABELS:
                raise Missing(f"{NO_TYPE_HISTORY}（同国他公司兜底不借字段「{spec['label']}」）")
            else:
                encoded = lookup.template_copy(template_id, template, control, spec)
                if borrowed:
                    _note(lookup, f"{spec['label']}：{_people(template.get(control))}（依据：{FALLBACK_BASIS}）")
            written.append({"controlId": control, "type": spec["type"], "value": encoded})
            preview.append((spec["label"], shown if shown is not None else encoded))
        if borrowed:
            _note(lookup, FALLBACK_WARNING)
        request = self._request()
        payload = request.payload(written)
        O.require(O.decode(payload)["receiveControls"] == written, "请求与拟写入值不一致")

        tag_ids = [entry["sid"] for entry in O.decode(tag_cell)] if tag_cell else []
        O.require(len(tag_ids) == len(values["user_tags"]), "用户标签与查得的标签行数不一致", Missing)
        tags = tuple(zip(tag_ids, values["user_tags"]))

        # 平台查重：对 name_variants 的每个变体分别做服务端精确查询，分页须完整（#62），合并后本地按 name_key 比较；
        # 任一次查询分页不完整或报错即不建。台账按 Message-ID 去重是另一道防线。
        same = set()
        try:
            for variant in name_variants(values["policy_name"]):
                same.update(sid.lower() for sid in lookup.api.find(variant, fold=name_key, require_page_signal=True))
        except O.OutletConflict:
            raise
        except Exception:
            raise O.Stop("平台查重分页不完整，未建单") from None
        O.require(not same, "平台已有同名记录，未建单")
        return Item(index=index, policy_id=policy_id, name=values["policy_name"], company=company, mode=mode,
                    controls=tuple(written), preview=tuple(preview), values=values, approval_control=approval_control,
                    tag_created=tag_created, checklist=merged, tags=tags, existing_same_tag=tuple(same_tag),
                    tag_ends=tag_ends,
                    adjustments=tuple(dict.fromkeys([*(str(a) for a in adjustments), *lookup.notes])))

    def _draft_cell(self, lookup, control, spec, value):
        if spec["type"] in O._SELECT:
            mapping = spec.get("draft_values") or {}
            keys = mapping.get(O.compact(value))
            if keys is None:
                keys = [lookup.option(control, value, f"本条缺字段「{spec['label']}」的选项")]
            return O.encode_cell(keys, spec)
        return O.draft_cell(value, spec)

    def bind_approval(self, item, url):
        """存档成功后把本批存档链接写进任务审批链接（附录 A2；测试单同一条路，合同 v1.2、G610）。"""
        O.require(O.receipt(url) and urlsplit(url).scheme == "https" and bool(urlsplit(url).hostname),
                  "本批存档链接无效，停单")
        spec = self.config["fields"][item.approval_control]
        controls = tuple({**cell, "value": O.encode_cell(url, spec)} if cell["controlId"] == item.approval_control
                         else cell for cell in item.controls)
        return replace(item, controls=controls)

    # ------------------------------------------------------------ create

    def create(self, item):
        """发一次网页建单请求。发出前失败 → Failed；已交给传输后任何异常 → Unknown（不重发）。"""
        if not isinstance(item, Item) or item.mode == "演练":
            return Failed("演练档不建单")
        if not item.approval_bound:
            return Failed("任务审批链接尚未绑定本批存档，未建单")
        request = None
        try:
            request = self._request()
            payload = request.payload(list(item.controls))
            with request.prepare(payload) as (send, read_id):
                send(lambda: None)
                return Created(read_id())
        except KeyboardInterrupt:
            raise
        except Exception as error:
            if request is None or not request.started:
                return Failed(str(error) if type(error) is O.Stop else "建单请求未发出")
            return Unknown(str(error) if type(error) is O.Stop else "建单结果未知")

    # ------------------------------------------------------------ readback

    def readback(self, record_id, item):
        fields = self.config["fields"]
        filled = set(self.flow.get("workflow_filled", []))
        try:
            with self._client() as client:
                api = self._api(client)
                raw = api.read(record_id)
                if raw is O._MISSING:
                    return Mismatch(("记录",), "回读不到新建记录")
                cells = api.detail(raw, record_id)
                differences, excluded, checked = [], [], 0
                for cell in item.controls:
                    control = cell["controlId"]
                    spec = fields[control]
                    if control in filled:
                        excluded.append(spec["label"])
                        continue
                    checked += 1
                    if not self._same(api, record_id, cell, cells.get(control, O._NO_CELL), spec, item):
                        differences.append(spec["label"])
        except O.OutletConflict:
            raise
        except Exception:
            return Mismatch(("记录",), "回读未确认，按不一致处理")
        if differences:
            return Mismatch(tuple(differences))
        return Match(checked, tuple(excluded))

    def _same(self, api, record_id, cell, actual, spec, item):
        if actual is O._NO_CELL:
            return False
        try:
            if spec["type"] == _RELATION:
                expected = {entry["sid"].lower() for entry in O.decode(cell["value"])}
                if isinstance(actual, list):
                    if not O.relation_list_matches(actual, [{"rowId": sid} for sid in expected]):
                        return False
                    actual = len(actual)
                if type(actual) is not int or actual != len(expected):
                    return False
                rows = api.relations(record_id, cell["controlId"])
                if not (len(rows) == len(expected) and {row["rowId"].lower() for row in rows} == expected):
                    return False
                if spec.get("draft") == "user_tags":
                    # 标签按（ID, 写入时全名）成对核对：当前全名缺失或改变即不一致（审核第 6 项）。
                    # 全名列：flow 显式登记的 tag_name_control，否则沿用 official.tag_relation.name_keys 的第一项。
                    name_control = self.flow.get("tag_name_control") or next(
                        iter(self.config.get("official", {}).get("tag_relation", {}).get("name_keys", [])), None)
                    if len(item.tags) != len(expected) or (item.tags and not name_control):
                        return False
                    current = {row["rowId"].lower(): row.get(name_control) for row in rows}
                    return all(current.get(sid.lower()) == name for sid, name in item.tags)
                return True
            if spec["type"] == _SUBTABLE:
                result = O.compare_relation(cell, actual, spec, lambda c: api.relations(record_id, c),
                                            item.values.get("packages", []), None)
                return result == "一致"
            return O.equivalent(cell["value"], O.encode_cell(actual, spec), spec)
        except O.OutletConflict:
            raise
        except Exception:
            return False

    # ------------------------------------------------------------ delete_test

    def _always_new(self, rows):
        """状态历史须从创建开始：恰有一条「空 → 新建」且时间严格早于其余改动，其余每条都是「新建 → 新建」。"""
        official = self.config["official"]
        status_map = official["status_map"]

        def status(value, label):
            return status_map.get(value) if value else (label or None)

        changes = [(O.utc(row["content"]["_createdAt"], platform=True), change) for row in rows
                   for change in row["content"]["logData"] if change["id"] == official["status_control"]]
        if not all(status(c["newValue"], c["newText"]) == O._NEW for _, c in changes):
            return False
        creations = [at for at, c in changes if status(c["oldValue"], c["oldText"]) is None]
        others = [at for at, c in changes if status(c["oldValue"], c["oldText"]) is not None]
        return (len(creations) == 1 and all(status(c["oldValue"], c["oldText"]) in (None, O._NEW) for _, c in changes)
                and all(creations[0] < at for at in others))

    def _history_hint(self, api, current):
        """状态历史提示：返回 (是否正面证明一直是「新建」, 短码)。短码 other_status 表示明确进过别的状态，调用方据此不删；
        其余短码（ok / empty / incomplete / invalid / unreadable / no_creation）都不拦。"""
        official = self.config["official"]
        status_map = official["status_map"]
        try:
            rows = api.history(current)
        except O.OutletConflict:
            raise
        except O.Stop as error:
            text = str(error)
            if "待配置" in text or "后续状态" in text:
                return False, "other_status"
            if "不能证明完整" in text:
                return False, "incomplete"
            return False, "invalid" if "结构无效" in text else "unreadable"
        except Exception:
            return False, "unreadable"
        if not rows:
            return False, "empty"
        try:
            for row in rows:
                for change in row["content"]["logData"]:
                    if change["id"] != official["status_control"]:
                        continue
                    for value, label in ((change["oldValue"], change["oldText"]),
                                         (change["newValue"], change["newText"])):
                        status = status_map.get(value) if value else (label or None)
                        if status is not None and status != O._NEW:
                            return False, "other_status"
            return (True, "ok") if self._always_new(rows) else (False, "no_creation")
        except Exception:
            return False, "invalid"

    def delete_test(self, record_id, ledger_name):
        """附录 A3：只删台账登记的测试单；删前三项核对，删除只发一次。"""
        if not (O.uuid_record(record_id) and O.receipt(ledger_name) and ledger_name.startswith(TEST_PREFIX)):
            return Failed("删除入参无效或名称不是测试单，未删除")
        with self._client() as client:
            api = self._api(client)
            try:
                raw = api.read(record_id)
                if raw is O._MISSING:
                    return Failed("删除前回读不到记录，未删除")
                current = api.record(api.detail(raw, record_id))
            except O.OutletConflict:
                raise
            except Exception:
                return Failed("删除前回读未确认，未删除")
            failure = _delete_mismatch(current, record_id, ledger_name)
            if failure:
                return Failed(failure)
            # 0.6.4.3（G696）：删除前置回到 D15 三项；状态历史只作提示（明道云日志有延迟，刚建的单常读不到创建记录）。
            # 只有历史明确出现过「新建」以外的状态才不删。
            proven, code = self._history_hint(api, current)
            _LOG.warning("approval_delete_history proven=%d reason=%s", int(proven), code)
            if code == "other_status":
                return Failed(HISTORY_OTHER)
            # 发删除前再回读一次名称、ID 与状态。
            try:
                raw = api.read(record_id)
                if raw is O._MISSING:
                    return Failed("删除前回读不到记录，未删除")
                current = api.record(api.detail(raw, record_id))
            except O.OutletConflict:
                raise
            except Exception:
                return Failed("删除前回读未确认，未删除")
            failure = _delete_mismatch(current, record_id, ledger_name)
            if failure:
                return Failed(failure)
            refused = None
            try:
                api.delete(replace(current, record_id=record_id))
            except O.OutletConflict:
                raise
            except O.Stop as error:
                refused = ("官方删除被拒（如 50013 无权限），单据保留，不重试" if str(error) == "官方接口结果未确认"
                           else "删除请求未确认，回读仍见记录，单据保留，不重试")
            except Exception:
                refused = "删除请求未确认，回读仍见记录，单据保留，不重试"
            # 无论删除调用结果如何都只回读一次：只有登记的「记录不存在」信号才算删除成功。
            try:
                after = api.read(record_id)
            except O.OutletConflict:
                raise
            except Exception:
                return Unknown("删除后回读未确认")
            if after is O._MISSING:
                return Deleted(record_id)
            if refused is not None:
                return Failed(refused)
            return Unknown("删除调用成功但回读仍见记录")


def check_create_envelope(parsed):
    """录制外形：state 为 1，data.resultCode 为 1。不符即视为结果未知（已发出，不重发）。"""
    O.require(isinstance(parsed, dict) and parsed.get("state") == 1 and isinstance(parsed.get("data"), dict)
              and parsed["data"].get("resultCode") == 1 and isinstance(parsed["data"].get("data"), dict),
              "建单回执未确认")


def _policy_id(draft):
    return draft.get("policy_id") if isinstance(draft, dict) else None


def _raw_name(draft, mode):
    try:
        name = draft["policy_name"]["value"]
    except (KeyError, TypeError):
        return None
    if not isinstance(name, str):
        return None
    return TEST_PREFIX + name if mode == "测试" and not name.startswith(TEST_PREFIX) else name


# ---------------------------------------------------------------- 只读现查（政策表历史）

@dataclass(frozen=True)
class CompanyContext:
    """本条公司与其历史政策（新到旧）。"""
    name: str             # 申请所指公司识别名
    company: str          # 公司关联行 ID
    company_id: object    # 隐藏数值字段「公司ID」
    rows: tuple           # 同公司历史政策列表行，按创建时间新到旧；已排除状态仍是「新建」的记录（#225）
    # 同公司全部政策（含「新建」），只用于同标签查重：机器人刚建、尚未提交的单也要拦住重复申请。
    all_rows: tuple = ()
    # 0.7.0（#251）：同标签查重另按 official.search.view_ids 各视图读同公司政策（history 视图不含「新建」「待审批」）。
    lookup_value: object = None       # 政策表查找字段「公司名称」的筛选值；None 时只看 all_rows（旧行为）
    company_control: object = None    # 政策表「公司」关联控件


# 专用包（0.9.0，F4.1e）：多包展开的历史集合不计入临时包、免费包等专用包。政策表子表行只带包名、不带销售品类型，
# 按命名规则判定：包名按大小写、空格、下划线、连字符、点切成词，任一词（或中文包名含）下列词即为专用包。
SPECIAL_PACKAGE_WORDS = ("free", "trial", "temp", "temporary", "test", "免费", "临时", "体验", "试用", "测试")


class HistoryRows(list):
    """history_packages 的结果：节目包行列表，另带所用历史政策的创建日期（UTC，YYYY-MM-DD；取不到为 None）
    与平台口径（「单平台」/「多平台」；判不出为 None）。按列表用时与旧返回值一致。"""

    created = None
    scope = None


def platform_scope(names):
    """包名集合的平台口径：按包名下划线前一段（与 approval.guard.platform 同口径）；任一包取不到前缀即判不出。"""
    plats = set()
    for name in names:
        head, sep, _ = (name or "").partition("_")
        if not (sep and head):
            return None
        plats.add(head.casefold())
    if not plats:
        return None
    return "多平台" if len(plats) >= 2 else "单平台"


def special_package(name):
    """包名是否为专用包（临时 / 免费 / 体验 / 测试等），规则见 SPECIAL_PACKAGE_WORDS。"""
    text = unicodedata.normalize("NFKC", str(name or "")).casefold()
    words = {word for word in text.replace("-", " ").replace("_", " ").replace(".", " ").split() if word}
    return any(word in words or (not word.isascii() and word in text) for word in SPECIAL_PACKAGE_WORDS)


def latest_same_type_done(lookup, context, values, controls):
    """S-0-5 规则：同公司 + 同政策类型 + 同优惠类型 + 状态「配置完成」，取创建时间最新 1 条；最新时刻并列即不唯一。"""
    row = _latest_done(lookup, context.rows, values, controls)
    return None if row is None else row["rowId"]


def same_country_done(lookup, context, values, controls):
    """0.7.0（#251，G714）兜底来源：同国其他公司 + 同政策类型 + 同优惠类型 + 「配置完成」，取创建时间最新 1 条
    （并列按 G686 取最新）。同国按公司表映射（见 `Lookup.same_country_rows`）；映射不可靠或没有来源返回 None。"""
    found = lookup.same_country_rows(context)
    if not found:
        return None
    rows = sorted((row for row, _ in found), key=lookup.created, reverse=True)
    row = _latest_done(lookup, rows, values, controls)
    if row is None:
        return None
    source = next(name for candidate, name in found if candidate is row)
    _note(lookup, f"照抄来源：同国他公司「{source}」同类型最近一条配置完成政策")
    return row["rowId"]


def _latest_done(lookup, ordered, values, controls):
    """按创建时间新到旧排好的历史政策里，同政策类型 + 同优惠类型 + 「配置完成」的最新一条；没有返回 None。"""
    history = lookup.config["flow"]["history"]
    done = history.get("done_status", "配置完成")
    status = lookup.config["official"]["status_control"]
    rows = [row for row in ordered
            if _text(row.get(controls["policy_type"])) == values["policy_type"]
            and _text(row.get(controls["benefit_type"])) == values["benefit_type"]
            and history_status(row.get(status), lookup.config["official"].get("status_map") or {}) == done]
    if not rows:
        return None
    if len(rows) > 1 and lookup.created(rows[0]) == lookup.created(rows[1]):
        # 0.6.4（G686）：创建时间并列时取最新一条（创建时间相同再按 rowid 倒序），写进自动调整。
        tied = [row for row in rows if lookup.created(row) == lookup.created(rows[0])]
        rows = sorted(tied, key=lambda row: str(row.get("rowId")), reverse=True)
        _note(lookup, "历史政策多条并列，取最新一条为照抄来源")
    return rows[0]


def _people(cell):
    """成员单元格的显示值（自动调整用）：姓名以「、」连接；读不出姓名时写「（未显示姓名）」，空为「（空）」。"""
    try:
        items = O.decode(cell) if isinstance(cell, str) and cell.startswith("[") else cell
    except Exception:
        items = None
    if items in (None, "", []):
        return "（空）"
    if not isinstance(items, list):
        return "（未显示姓名）"
    names = [next((i[k] for k in ("fullname", "fullName", "name") if O.receipt(i.get(k))), None)
             if isinstance(i, dict) else None for i in items]
    return "、".join(names) if names and all(names) else "（未显示姓名）"


def _note(lookup, text):
    notes = getattr(lookup, "notes", None)
    if isinstance(notes, list) and text not in notes:
        notes.append(text)


def default_tags(lookup, context, names, end_date):
    """按全名逐字现查标签表。返回（已编码关联单元格, ((全名, 创建时间), ...)）。"""
    return web_tags(lookup, context, names, end_date)


def web_tags(lookup, context, names, end_date):
    """标签表现查：全名逐字相同（不归一）且唯一；R8 政策结束日期不晚于标签结束日期。"""
    columns = lookup.config["flow"]["web"]["tag"]["columns"]
    latest = O.calendar_date(end_date, "政策结束日期无效")
    selected, created, ends = [], [], []
    for name in names:
        # 基础名与「全名_image」各按标签名称列精确等于筛选一次，不用关键词搜索。
        found = lookup.web_rows("tag", "", lookup.equals("tag", "name", name))
        shadow = [] if name.endswith(IMAGE_SUFFIX) else lookup.web_rows(
            "tag", "", lookup.equals("tag", "name", name + IMAGE_SUFFIX))
        if image_shadow_conflict(name, [*found, *shadow], columns, context):
            # 0.6.4（G686）：同时有 X 与 X_image 时先按 #225 规律选，规律覆盖不到取与申请写法一致的 X，仍选不出交人工。
            pick = shadow_pick(getattr(lookup, "shadow", None), context.company)
            base = [row for row in found if row.get(columns["name"]) == name]
            if pick == "image":
                found = [row for row in shadow if row.get(columns["name"]) == name + IMAGE_SUFFIX]
                _note(lookup, f"标签选用 {name}{IMAGE_SUFFIX}（依据：#225 影子标签规律）")
            elif pick == "base" and base:
                _note(lookup, f"标签选用 {name}（依据：#225 影子标签规律）")
            elif base:
                _note(lookup, f"标签选用 {name}（依据：申请原文写法；另有 {name}{IMAGE_SUFFIX}）")
            else:
                raise Missing("标签存在 _image 影子版本：需人工选择")
        rows = [row for row in found if row.get(columns["name"]) in (name, name + IMAGE_SUFFIX)]
        if not rows:
            raise Missing("缺标签：需配置人先建")
        if len(rows) > 1:
            # 0.6.4（G686）：同名标签多条时取创建时间最新的一条。
            rows = sorted(rows, key=lambda row: str(row.get("ctime") or ""), reverse=True)[:1]
            _note(lookup, f"标签 {name} 有多条同名记录，取创建时间最新一条")
        row, = rows
        tag_end = row.get(columns["end"])
        O.require(isinstance(tag_end, str) and len(tag_end) >= 10, R8_TAG_END_UNKNOWN, Missing)
        O.require(latest <= O.calendar_date(tag_end[:10], R8_TAG_END_INVALID), R8_TAG_END_EARLIER)
        selected.append(row["rowid"])
        chosen = row.get(columns["name"]) or name   # 选用影子标签时为 X_image
        created.append((chosen, row.get("ctime")))
        ends.append((chosen, tag_end[:10]))
    O.require(len({s.lower() for s in selected}) == len(selected), "不同用户标签对应同一条记录")
    return O.compact([{"sid": s} for s in selected]), tuple(created), tuple(ends)


IMAGE_SUFFIX = "_image"
CACHE_TABLE_NAMES = {"company": "公司表", "tariff": "资费表", "tag": "标签表"}
# R8 由明道云侧现查判定（0.6.3 F1、G669）：原因码带「R8」，演练产出与台账可直接看出。
R8_TAG_END_UNKNOWN = "R8 标签结束日期查不到"
R8_TAG_END_EARLIER = "R8 标签结束日期早于政策结束"
R8_TAG_END_INVALID = "R8 标签结束日期无效"
TEST_TAG_EXPIRED = "测试档：标签已过期"
UNVERIFIED_COMBINATION = "该类型尚未经真实回读验证"


def shadow_pick(rules, company_sid):
    """#225 shadow_tags.json：`{"schema": "qianshu-shadow-tags/N", "companies": {公司行 ID: {"pick": "base"|"image", ...}}}`。
    读不懂或本公司没有结论时返回 None。"""
    if not isinstance(rules, dict) or not str(rules.get("schema", "")).startswith("qianshu-shadow-tags/"):
        return None
    companies = rules.get("companies")
    if not isinstance(companies, dict):
        return None
    entry = next((v for k, v in companies.items() if str(k).lower() == str(company_sid).lower()), None)
    pick = entry.get("pick") if isinstance(entry, dict) else None
    return pick if pick in ("base", "image") else None


def image_shadow_conflict(name, rows, columns, context):
    """G623：申请写基础名，而标签表里有同公司的 `<全名>_image` 影子标签时（不论基础标签在不在），不猜、本条不建。
    申请全名本身以 `_image` 结尾时照常逐字匹配。判定集中在此，ask3 方案定后可替换为选影子标签。
    标签表登记了 `company` 列时只算同公司的影子；未登记时任何公司的影子都算（从严）。"""
    if name.endswith(IMAGE_SUFFIX):
        return False
    shadows = [row for row in rows if row.get(columns["name"]) == name + IMAGE_SUFFIX]
    if "company" in columns:
        shadows = [row for row in shadows
                   if context.company.lower() in (s.lower() for s in _relation_sids(row.get(columns["company"])))]
    return bool(shadows)


def _delete_mismatch(current, record_id, ledger_name):
    if current.name != ledger_name:
        return "删除前名称与台账不一致，未删除"
    if current.record_id.lower() != record_id.lower():
        return "删除前记录 ID 与台账不一致，未删除"
    if current.status != O._NEW:
        return "删除前状态不是「新建」，未删除"
    return None


def _country_confirmed(draft, company):
    """本条国家须已确定且等于本封：有值、无需确认、陈述状态「确定」、陈述值与候选都只有本封国家。"""
    results = draft.get("field_results") if isinstance(draft, dict) else None
    country = results.get("country") if isinstance(results, dict) else None
    statement = country.get("statement") if isinstance(country, dict) else None
    if not isinstance(statement, dict):
        return False
    candidates = statement.get("candidates")  # 键须存在；只有空列表或全为本封国家才放行
    return (country.get("value") == company and country.get("has_value") is True
            and country.get("needs_confirmation") is False and statement.get("status") == "确定"
            and statement.get("value") == company and isinstance(candidates, list)
            and all((c.get("value") if isinstance(c, dict) else c) == company for c in candidates))


def _relation_sids(value):
    """网页读接口的关联列：列表或其 JSON 串，元素须含 sid；读不懂即按证据不足停下。"""
    try:
        items = json.loads(value) if isinstance(value, str) else value
        O.require(isinstance(items, list) and all(isinstance(i, dict) and O.receipt(i.get("sid")) for i in items),
                  "关联列无法核对")
    except (ValueError, O.Stop):
        raise Missing("资费表公司关联无法核对") from None
    return [i["sid"] for i in items]


CHECKLIST_SCHEMA = "qianshu-country-checklist/2"


def checklist_items(checklist, company_id, policy_type, benefit_type):
    """#225「建单时现查 / 必须预配」清单读取入口（#228 合同附录 B，schema /2）。

    结构：`{"schema": "qianshu-country-checklist/2", "countries": [{"key": 公司ID, "names": [...], "items": {项: {...}},
    "combos": [{"policy_type": …, "offer_type": …, "count": n, "items": {项: {...}}}]}]}`。每个元素是一家公司。
    同名项组合级覆盖公司级；`hit_rate` / `agree_rate` / `new_value_rate` 只原样带回作记录，不参与建单判定。
    清单缺失、schema 不符或本公司未登记时返回空字典（调用方按现查与历史复用规则执行）。
    """
    if not isinstance(checklist, dict) or checklist.get("schema") != CHECKLIST_SCHEMA:
        return {}
    entries = [c for c in checklist.get("countries", []) if isinstance(c, dict)
               and str(c.get("key")) == str(company_id)]
    if len(entries) != 1:
        return {}
    entry, = entries
    merged = {k: v for k, v in (entry.get("items") or {}).items() if isinstance(v, dict)}
    for combo in entry.get("combos") or []:
        if isinstance(combo, dict) and (combo.get("policy_type"), combo.get("offer_type")) == (policy_type,
                                                                                              benefit_type):
            merged.update({k: v for k, v in (combo.get("items") or {}).items() if isinstance(v, dict)})
    return merged


# 照抄来源、节目包复用与公司ID只认「已配置」及其后的状态（审核 #3）；私有配置 history.configured_statuses 可改。
CONFIGURED_STATUSES = ("配置完成", "生效政策")


def history_status(cell, status_map):
    """按官方记录读取同一规则解码政策状态：选项 key 与显示文本各查 status_map，两者都命中须一致；
    只有显示文本时按文本查。缺失、解码不了或映射冲突返回 None。"""
    if isinstance(cell, str) and cell.startswith("["):
        try:
            cell = O.decode(cell)
        except Exception:
            return None
    if isinstance(cell, list):
        if len(cell) != 1 or not isinstance(cell[0], dict):
            return None
        key, label = cell[0].get("key"), cell[0].get("value", cell[0].get("name"))
        by_key = status_map.get(key) if isinstance(key, str) and key else None
        by_label = status_map.get(label) if isinstance(label, str) and label else None
        if by_key is not None and by_label is not None and by_key != by_label:
            return None
        return by_key if by_key is not None else by_label
    if isinstance(cell, str) and cell:
        return status_map.get(cell)
    return None


def _text(cell):
    """选项或文本单元格的显示文本。"""
    if isinstance(cell, str):
        if cell.startswith("["):
            try:
                cell = O.decode(cell)
            except Exception:
                return cell
        else:
            return cell
    if isinstance(cell, list) and len(cell) == 1 and isinstance(cell[0], dict):
        return cell[0].get("value", cell[0].get("name"))
    return None


class Lookup:
    """一次 plan 内的只读现查，按公司与记录缓存。"""

    def __init__(self, api, config, web=None, cache=None):
        self.api, self.config, self.web, self.cache = api, config, web, cache
        self._web_rows = {}
        self._history = {}
        self._schema = None
        self._templates = {}
        self._relations = {}
        self._country = {}   # 0.7.0（G714）：公司行 ID（小写）→（公司表本公司行, 同 COUNTRY_ID 各行）

    def _list(self, view, control, value):
        return self._query(view, [_condition(control, "eq", value)])

    def _query(self, view, conditions):
        """官方接口按视图 + 筛选条件（AND）读全部分页；读失败或分页信号不全抛 Stop。"""
        api = self.api
        O.require(conditions and all(isinstance(c, dict) for c in conditions), "历史政策查询条件无效")
        url = api.origin + api.config["search"]["path"]

        def fetch(page):
            body = {"viewId": view, "pageSize": api.page_size, "pageIndex": page,
                    "filter": {"type": "group", "logic": "AND", "children": list(conditions)}}
            with api.client.stream("POST", url, json=body, follow_redirects=False, headers=api._headers) as response:
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    O.require(len(raw) <= O._LIMIT, "官方接口响应超出限制")
                status = response.status_code
            payload = O.decode(raw)
            O.require(200 <= status < 300 and isinstance(payload, dict) and payload.get("success") is True
                      and payload.get("error_code", 1) == 1 and isinstance(payload.get("data"), dict),
                      "官方接口结果未确认")
            data = dict(payload["data"])
            for key in ("total", "pageIndex", "pageSize", "hasMore"):
                if key in payload:
                    data.setdefault(key, payload[key])
            return data
        try:
            return list(api.page_rows(fetch, api.page_size, require_page_signal=True))
        except O.Stop:
            raise O.Stop("历史政策查询分页不完整") from None

    def _get(self, path):
        api = self.api
        with api.client.stream("GET", api.origin + path, follow_redirects=False, headers=api._headers) as response:
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                O.require(len(body) <= O._LIMIT, "官方接口响应超出限制")
            status = response.status_code
        payload = O.decode(body)
        O.require(200 <= status < 300 and isinstance(payload, dict) and payload.get("success") is True
                  and payload.get("error_code", 1) == 1, "官方接口结果未确认")
        return payload.get("data")

    def option(self, control, value, reason):
        """选项型草稿字段没有私有映射时，按政策表表结构的选项显示名唯一匹配。"""
        if self._schema is None:
            data = self._get(self.api.config["search"]["path"].removesuffix("/rows/list"))
            O.require(isinstance(data, dict) and isinstance(data.get("fields"), list), "表结构读取未确认")
            self._schema = {f["id"]: f for f in data["fields"] if isinstance(f, dict) and O.receipt(f.get("id"))}
        spec = self._schema.get(control)
        options = spec.get("options") if isinstance(spec, dict) else None
        matches = [o["key"] for o in options or [] if isinstance(o, dict) and o.get("value") == value
                   and O.receipt(o.get("key")) and not o.get("isDeleted")]
        if len(matches) != 1:
            raise Missing(reason)
        return matches[0]

    def created(self, row):
        key = self.config["flow"]["history"].get("created_key", "_createdAt")
        value = row.get(key, row.get("_createdAt", row.get("ctime")))
        return O.utc(value, platform=True)

    def relation_items(self, row_id, cell, control):
        """关联单元格 → [(行 ID, 显示名)]；计数形态改读该记录的关联行。"""
        if isinstance(cell, str) and cell.startswith("["):
            cell = O.decode(cell)
        if isinstance(cell, list):
            items = []
            for entry in cell:
                O.require(isinstance(entry, dict), "关联单元格格式无效")
                sid = entry.get("sid", entry.get("rowid", entry.get("rowId")))
                O.require(O.receipt(sid), "关联单元格格式无效")
                items.append((sid, entry.get("name")))
            return items
        if cell in ("", 0):
            return []
        # 控件没随列表返回或为 null：不当空，显式读该记录的关联行。
        O.require(cell is None or (type(cell) is int and cell > 0), "关联单元格格式无效")
        rows = self.relations(row_id, control)
        O.require(cell is None or len(rows) == cell, "关联计数与关联行不一致")
        keys = ("name", *self.config["official"]["tag_relation"]["name_keys"], *self.config["flow"].get(
            "relation_name_keys", []))
        return [(row["rowId"], next((row[k] for k in keys if O.receipt(row.get(k))), None)) for row in rows]

    def relations(self, row_id, control):
        if (row_id, control) not in self._relations:
            self._relations[(row_id, control)] = self.api.relations(row_id, control)
        return self._relations[(row_id, control)]

    # 本公司：公司、公司ID ----------------------------------------------

    def web_rows(self, table, keyword, equals=None):
        key = (table, keyword, equals)
        if key not in self._web_rows:
            self._web_rows[key] = self._cached_rows(table, keyword, equals)
        rows, note = self._web_rows[key]
        if note:
            _note(self, note)   # 同一次 plan 内后续条目复用时也注明来源
        return rows

    def _cached_rows(self, table, keyword, equals):
        """0.6.5（G680）：先查本地缓存，命中且未过期直接用；未命中或过期查网页一次并回写（空结果从不当命中）。
        网页查询抛异常时有缓存（含过期）即用缓存并注明，没有缓存照旧抛出。返回 (rows, 自动调整注记或 None)。"""
        cache = self.cache
        if cache is None:
            return self.web.rows(table, keyword, equals=equals), None
        try:
            entry = cache.get(table, keyword, equals)
        except Exception:
            entry = None
        if entry is not None and entry[2]:
            _LOG.info("mingdao_cache table=%s result=hit", table)
            # 审核 P0：三张表命中缓存都写进自动调整，便于人工核对（资费、公司中途换行时看得出按缓存判定）。
            return entry[0], f"{CACHE_TABLE_NAMES[table]}按本地缓存（{entry[1]:%Y-%m-%d} 抓取）"
        try:
            rows = self.web.rows(table, keyword, equals=equals)
        except Exception:
            if entry is None:
                _LOG.info("mingdao_cache table=%s result=miss", table)
                raise
            _LOG.warning("mingdao_cache table=%s result=stale_fallback", table)
            return entry[0], f"{CACHE_TABLE_NAMES[table]}按本地缓存（{entry[1]:%Y-%m-%d} 抓取，网页现查失败）"
        _LOG.info("mingdao_cache table=%s result=miss", table)
        try:
            cache.put(table, keyword, equals, rows)
        except Exception as error:
            _LOG.warning("mingdao_cache_write_failed table=%s error=%s", table, type(error).__name__)
        return rows, None

    def equals(self, table, column, value):
        """按列精确等于筛选条件：（控件 ID, 值, dataType）。dataType 取 `flow.web.<表>.data_types.<列>`，默认 2（文本）。"""
        spec = self.config["flow"]["web"][table]
        return spec["columns"][column], str(value), spec.get("data_types", {}).get(column, 2)

    def web_company(self, lookup_value, company_name):
        """公司表现查：中文名（Name_CN）或公司代码（Code）精确相等。多家时按 `company_codes`
        （rules/companies.txt 关键词所得公司显示名 → Code）定位；定位不了即 G620「公司不确定」。"""
        flow = self.config["flow"]
        columns = flow["web"]["company"]["columns"]
        # 首次查询按 Name_CN、Code 两列各精确筛选一次，不用关键词。
        found = {}
        for column in ("name_cn", "code"):
            for row in self.web_rows("company", "", self.equals("company", column, lookup_value)):
                found.setdefault(row["rowid"].lower(), row)
        rows = [row for row in found.values()
                if lookup_value in (row.get(columns["name_cn"]), row.get(columns["code"]))]
        if not rows:
            raise Missing("本公司在公司表中查不到")
        code = flow.get("company_codes", {}).get(company_name)
        if code is not None:
            # 登记了公司代码时，只命中一行也要求代码相等。
            rows = [row for row in rows if row.get(columns["code"]) == code]
        if len(rows) > 1 and code is None:
            # 0.6.4（G686）：中文名与公司代码各命中一家时，取中文名逐字相等的一家（解析侧已按 F7 / 发件人 / 默认公司选定）。
            named = [row for row in rows if row.get(columns["name_cn"]) == lookup_value]
            if len(named) == 1:
                rows = named
                _note(self, f"公司按解析所得公司「{company_name}」的中文名定位（另有代码同名的公司）")
        if len(rows) != 1:
            raise Missing(UNCERTAIN_COMPANY)  # 仍定位不了：交人工
        row, = rows
        # 命中行须有 Code；同一 COUNTRY_ID 下有多家公司时，须在 company_codes 登记且代码一致（第二轮第 5 项）。
        country_id = row.get(columns["country_id"])
        if not O.receipt(row.get(columns["code"])) or country_id in (None, ""):
            raise Missing(UNCERTAIN_COMPANY)
        siblings = [r for r in self.web_rows("company", "", self.equals("company", "country_id", country_id))
                    if str(r.get(columns["country_id"])) == str(country_id)]
        O.require(any(r.get("rowid") == row["rowid"] for r in siblings), UNCERTAIN_COMPANY, Missing)
        self._country[row["rowid"].lower()] = (row, tuple(siblings))
        if len(siblings) > 1 and code is None:
            # 0.6.4（G686）：同国多家公司、未登记公司代码时，按公司表精确命中的这一家取值（解析侧已按 F7 / 默认公司选定）。
            _note(self, f"同国多家公司，按解析所得公司「{company_name}」取值（未登记公司代码）")
        O.require(row.get(columns["id"]) not in (None, ""), "本条公司ID缺失", Missing)
        return row["rowid"], row[columns["id"]]

    def web_tariff(self, context, tariff, start_date):
        """资费表现查（审核第 4 项）：先按公司关联（行 ID）限定，再要求包、计划、单位、版本逐字相同，
        且生效区间含调整后的开始日期（开始日必填；结束日列须返回，明确为空才视为未截止）；适用行须唯一。缺列或取值读不懂即不建。"""
        columns = self.config["flow"]["web"]["tariff"]["columns"]
        start = O.calendar_date(start_date, "开始日期无效")
        version = tariff.get("version") or None
        rows = []
        unlinked = False
        for row in self.web_rows("tariff", "", self.equals("tariff", "package", tariff["base_package"])):
            O.require(all(columns[key] in row for key in ("package", "price_plan", "unit", "version", "start", "end")),
                      "资费表缺列，无法核对", Missing)
            # 0.6.4（G686）：资费表没有可读的公司关联列时，不再整条拦下，改按包名、计划、单位、版本与生效区间匹配。
            try:
                sids = _relation_sids(row[columns["company"]]) if columns["company"] in row else None
            except Missing:
                sids = None
            if sids is None or not sids:
                unlinked = True
            elif [sid.lower() for sid in sids] != [context.company.lower()]:
                continue
            if (row[columns["package"]], row[columns["price_plan"]], row[columns["unit"]], row[columns["version"]] or None) \
                    != (tariff["base_package"], tariff["price_plan"], tariff["unit"], version):
                continue
            begin, end = row[columns["start"]], row.get(columns["end"])
            O.require(isinstance(begin, str) and len(begin) >= 10, "资费生效区间无法核对", Missing)
            O.require(end in (None, "") or (isinstance(end, str) and len(end) >= 10), "资费生效区间无法核对", Missing)
            if O.calendar_date(begin[:10], "资费生效区间无法核对") <= start and (
                    end in (None, "") or start <= O.calendar_date(end[:10], "资费生效区间无法核对")):
                rows.append(row)
        if len(rows) != 1:
            raise Missing("本条资费行查不到或不唯一")
        if unlinked:
            _note(self, "资费按包名与国家匹配（资费表无公司关联列）")
        return O.compact([{"sid": rows[0]["rowid"]}])

    def company(self, name, lookup_value, company_name, company_control, history):
        """公司与公司ID取自公司表现查；政策表查找字段「公司名称」等于 lookup_value 且公司关联等于本公司的历史政策
        （080 #259：按公司关联筛选直接查，不再逐行读关联），只用于照抄来源、节目包复用和同标签查重，并核对公司ID一致。"""
        sid, company_id = self.web_company(lookup_value, company_name)
        own = self._own_rows(history["view"], history["company_name_control"], lookup_value, company_control, sid,
                             "历史政策公司关联读取未确认")
        everything = sorted(own, key=self.created, reverse=True)
        # #225 清单 + 审核 #3：照抄来源、节目包复用与公司ID只取状态正面确认为「已配置」及其后的历史政策；
        # 状态按选项 key / 显示文本经 status_map 解码，缺失、解码不了或不在登记集合内的一律不作来源。
        official = self.config["official"]
        status, status_map = official["status_control"], official.get("status_map") or {}
        configured = set(history.get("configured_statuses") or CONFIGURED_STATUSES)
        ordered = [row for row in everything if history_status(row.get(status), status_map) in configured]
        try:
            written = self._company_id(ordered, history["company_id_control"])
        except Missing:
            written = None
        if written is None or str(written) != str(company_id):
            # 0.6.4（G686）：历史政策的公司ID缺失、不唯一或与公司表不一致时，以公司表为准。
            _note(self, "公司ID取公司表值（历史政策公司ID缺失、不唯一或不一致）")
            written = company_id
        return CompanyContext(name, sid, written, tuple(ordered), tuple(everything), lookup_value, company_control)

    def same_country_rows(self, context):
        """0.7.0（#251，G714）同国他公司的「已配置」历史政策：[(行, 来源公司中文名)]，各公司内按创建时间新到旧。

        国家映射取公司表：与本公司 COUNTRY_ID 相同的其他公司行。政策表的「公司名称」「公司编码」按公司区分，
        同一真实国家下各公司取值不同，不能直接拿来判同国；COUNTRY_ID 也有非真实国家的分组（如总部类主体）
        和已删除主体，所以另要求本公司与他公司的中文名都以本封国家的查找值开头，不满足的他公司不作来源。
        映射取不到（本公司未经公司表现查、查找值缺失）返回空列表，调用方按「本公司缺该类型历史政策」交人工。
        他公司政策按政策表「公司名称」等于其中文名且公司关联等于该公司筛选读取（080 #259）；读取问题照常抛出（不建）。"""
        own = self._country.get(str(context.company).lower())
        prefix = context.lookup_value
        if own is None or not O.receipt(prefix):
            return []
        columns = self.config["flow"]["web"]["company"]["columns"]
        row, siblings = own
        if not str(row.get(columns["name_cn"]) or "").startswith(prefix):
            return []
        history = self.config["flow"]["history"]
        official = self.config["official"]
        status, status_map = official["status_control"], official.get("status_map") or {}
        configured = set(history.get("configured_statuses") or CONFIGURED_STATUSES)
        found = []
        for other in siblings:
            sid, name = other.get("rowid"), other.get(columns["name_cn"])
            if not O.receipt(sid) or sid.lower() == row["rowid"].lower():
                continue
            if not (isinstance(name, str) and name.startswith(prefix)):
                continue
            rows = [policy for policy in self._own_rows(history["view"], history["company_name_control"], name,
                                                        context.company_control, sid, "历史政策公司关联读取未确认")
                    if history_status(policy.get(status), status_map) in configured]
            found.extend((policy, name) for policy in sorted(rows, key=self.created, reverse=True))
        return found

    def own_company_name(self, context):
        """0.7.0（G714）兜底时「公司名称-使用」取本公司公司表的值：列登记在 `flow.web.company.columns.name_en`。
        未登记或取不到时抛 Missing（该字段不是解析草稿字段，接不上模型补全，交人工）。"""
        column = self.config["flow"]["web"]["company"]["columns"].get("name_en")
        own = self._country.get(str(context.company).lower())
        value = own[0].get(column) if own is not None and O.receipt(column) else None
        if not (isinstance(value, str) and value.strip()):
            raise Missing(FALLBACK_OWN_NAME_MISSING)
        return value

    def _own_rows(self, view, name_control, value, company_control, sid, reason):
        """080（#259）：按「公司名称」等于 value 且公司关联等于 sid 筛选读该视图全部记录（替代逐行读公司关联），
        按 (视图, value, sid) 缓存。返回行再按单元格自检（`_own`）：明确只关联本公司或单元格没随列表返回（null）的留下，
        关联了多家的剔除（与原「关联恰为本公司」口径一致），与筛选矛盾的抛 Missing(reason)。读失败、分页不全照旧抛 Stop。"""
        O.require(O.receipt(sid), reason, Missing)
        key = (view, value, sid.lower())
        if key not in self._history:
            self._history[key] = self._query(view, [_condition(name_control, "eq", value),
                                                    _condition(company_control, "eq", sid)])
        return [row for row in self._history[key] if _own(row, company_control, sid, reason)]

    def dedup_rows(self, context):
        """0.7.0（#251）同标签查重用的同公司政策：history 视图所得的 all_rows，并上 official.search.view_ids
        各视图按「公司名称」+ 公司关联筛选所得（覆盖「新建」「待审批」等未终结状态；080 #259 起不再逐行读关联），
        按 rowId 去重。按公司缓存；任一视图读取失败、分页不全或返回行与筛选矛盾，即「同标签查重未确认」。"""
        rows = {row["rowId"].lower(): row for row in context.all_rows or context.rows}
        if context.lookup_value is None:
            return list(rows.values())
        history = self.config["flow"]["history"]
        try:
            fetched = [row for view in self.config["official"]["search"]["view_ids"]
                       for row in self._own_rows(view, history["company_name_control"], context.lookup_value,
                                                 context.company_control, context.company, SAME_TAG_UNCONFIRMED)]
        except O.OutletConflict:
            raise
        except Exception:
            raise Missing(SAME_TAG_UNCONFIRMED) from None
        for row in fetched:
            rows.setdefault(row["rowId"].lower(), row)
        return list(rows.values())

    @staticmethod
    def _company_id(ordered, control):
        """「公司ID」只作待写入值：同公司（按公司关联判定）最近一条非空记录的值，且该公司下非空值唯一。
        同公司筛选从不用这个数值字段（更早的记录常为空）。"""
        ids = {O.compact(row.get(control)) for row in ordered if row.get(control) not in (None, "")}
        if len(ids) != 1:
            raise Missing("本条公司ID不唯一或缺失")
        return next(row.get(control) for row in ordered if row.get(control) not in (None, ""))

    def template_cells(self, template_id):
        if template_id not in self._templates:
            raw = self.api.read(template_id)
            if raw is O._MISSING:
                raise Missing("本公司缺该类型历史政策（照抄来源记录不存在）")
            self._templates[template_id] = self.api.detail(raw, template_id)
        return self._templates[template_id]

    def template_copy(self, template_id, template, control, spec):
        cell = template.get(control, O._NO_CELL)
        O.require(cell is not O._NO_CELL, f"照抄来源缺字段「{spec['label']}」", Missing)
        kind = spec["type"]
        if kind == _RELATION:
            items = self.relation_items(template_id, cell, control)
            return O.encode_cell([{"sid": sid} for sid, _ in items], spec)
        O.require(kind != _SUBTABLE, f"字段「{spec['label']}」为子表，060 flow 未接入", Missing)
        if kind == 10:
            items = O.unpack_array(cell)
            cell = [item["key"] if isinstance(item, dict) else item for item in items]
        return O.encode_cell(cell, spec)

    # 本条：节目包、标签、资费 ---------------------------------------------

    def packages(self, context, control, packages):
        """逐包行在同公司最近一条含相同（当前包, 赠送包）的历史政策子表行里找；同名包常有新旧两条产品记录，须取最近。"""
        spec = self.config["fields"][control]
        children = spec["children"]
        cells = []
        for package in packages:
            wanted = O.draft_package_names(package)
            for row in context.rows:
                # 只有空串、0、[] 才算明确为空；控件没随列表返回或值为 null 都显式读这一条的关联行，不跳过。
                if row.get(control) in ("", 0, []):
                    continue
                # 只有完整读到且确认零命中才回退到更早一条（审核第 3 项）；读失败、分页不全、缺子控件、
                # 同一行内该包对不唯一，都按「节目包读取未确认」停下。
                try:
                    rows = self.relations(row["rowId"], control)
                    O.require(isinstance(rows, list) and all(isinstance(r, dict) and children.keys() <= r.keys()
                                                             for r in rows), PACKAGES_UNCONFIRMED)
                    matches = [r for r in rows if O.relation_package_names(r, spec) == wanted]
                except O.OutletConflict:
                    raise
                except Exception:
                    raise Missing(PACKAGES_UNCONFIRMED) from None
                if not matches:
                    continue
                if len(matches) != 1:
                    raise Missing(PACKAGES_UNCONFIRMED)
                match, = matches
                cells.append([{"controlId": key, "value": match[key] if isinstance(match[key], str)
                               else O.encode_cell(match[key], child)} for key, child in children.items()])
                break
            else:
                raise Missing("本条缺节目包（同公司历史政策中无该包对）")
        return O.compact(cells)

    def same_tag(self, context, control, tag_ids, start_control, end_control):
        """同公司现有政策里关联了本条任一标签的，返回 [(记录 ID, 开始日期, 结束日期)]；日期读不到为 None。

        080（#259）：history 视图与 official.search.view_ids 各视图按「公司名称」+ 公司关联 eq 本公司 + 标签关联 in
        本条标签筛选直接查，不再逐行读标签关联。命中须落在同公司政策（`dedup_rows`）之内、且标签单元格不是明确为空，
        否则视为筛选结果异常；任一读失败、分页不全或结果异常即「同标签查重未确认」。本条没有标签直接返回空（不发 in []）。
        没有「公司名称」筛选值（lookup_value 为 None）的旧口径仍逐行读关联。"""
        wanted = {sid.lower() for sid in tag_ids}
        if not wanted:
            return []
        if context.lookup_value is None:
            return self._same_tag_by_rows(context, control, wanted, start_control, end_control)
        own = {row["rowId"].lower(): index for index, row in enumerate(self.dedup_rows(context))}
        history = self.config["flow"]["history"]
        views = dict.fromkeys([history["view"], *self.config["official"]["search"]["view_ids"]])
        values = sorted(dict((sid.lower(), sid) for sid in tag_ids).values(), key=str.lower)
        hits = {}
        try:
            for view in views:
                key = ("same_tag", view, context.lookup_value, context.company.lower(), tuple(v.lower() for v in values))
                if key not in self._history:
                    self._history[key] = self._query(view, [
                        _condition(history["company_name_control"], "eq", context.lookup_value),
                        _condition(context.company_control, "eq", context.company),
                        _condition(control, "in", list(values))])
                for row in self._history[key]:
                    row_id = row.get("rowId")
                    O.require(O.receipt(row_id) and row_id.lower() in own, SAME_TAG_UNCONFIRMED)
                    O.require(row.get(control) not in ("", 0, []), SAME_TAG_UNCONFIRMED)
                    if row_id.lower() not in hits:
                        hits[row_id.lower()] = (row_id, _day(row.get(start_control)), _day(row.get(end_control)))
        except O.OutletConflict:
            raise
        except Exception:
            raise Missing(SAME_TAG_UNCONFIRMED) from None
        return [hits[key] for key in sorted(hits, key=own.get)]   # 与逐行读时同序（dedup_rows 顺序）

    def _same_tag_by_rows(self, context, control, wanted, start_control, end_control):
        """旧口径（无「公司名称」筛选值）：逐行读标签关联。"""
        hits = []
        for row in self.dedup_rows(context):
            value = row.get(control)
            if value in ("", 0, []):
                continue
            try:
                if value is None:
                    ids = [r["rowId"] for r in self.relations(row["rowId"], control)]
                else:
                    ids = [sid for sid, _ in self.relation_items(row["rowId"], value, control)]
                ids = {sid.lower() for sid in ids}
            except O.OutletConflict:
                raise
            except Exception:
                raise Missing(SAME_TAG_UNCONFIRMED) from None
            if ids & wanted:
                hits.append((row["rowId"], _day(row.get(start_control)), _day(row.get(end_control))))
        return hits


def _condition(field, operator, value):
    return {"type": "condition", "field": field, "operator": operator, "value": value}


def _own(row, control, sid, reason):
    """按公司关联筛选返回的一行是否「只关联本公司」（不发请求）：单元格为 null / 缺失（列表接口不带关联）信筛选；
    计数 1 或明细恰为本公司为是；计数或明细多于 1 家且含本公司为否（原口径要求恰为本公司）；
    明确为空、明细不含本公司或格式读不懂，与筛选矛盾，抛 Missing(reason)。"""
    if not (isinstance(row, dict) and O.receipt(row.get("rowId"))):
        raise Missing(reason)
    cell = row.get(control)
    if cell is None:
        return True
    if type(cell) is int and cell > 0:
        return cell == 1
    try:
        if isinstance(cell, str) and cell.startswith("["):
            cell = O.decode(cell)
        O.require(isinstance(cell, list) and cell and all(isinstance(e, dict) for e in cell), reason)
        ids = [str(e.get("sid", e.get("rowid", e.get("rowId")))).lower() for e in cell]
    except Exception:
        raise Missing(reason) from None
    if sid.lower() not in ids:
        raise Missing(reason)
    return ids == [sid.lower()]


def _day(value):
    """日期单元格取「YYYY-MM-DD」；读不到返回 None（不报错）。"""
    if isinstance(value, str) and len(value) >= 10:
        try:
            return O.calendar_date(value[:10], "日期无效").isoformat()
        except O.Stop:
            return None
    return None
