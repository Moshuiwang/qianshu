"""060 主路端口适配层（Trace #221 S-1-4）。

把 S-1-1 的端口（ports.py）接到 S-1-2 的明道云 `mingdao.flow.Flow` 与 S-1-3 的存档 `feishu.archive.publish`、
群汇报 `feishu.report.Reporter`。原则：拿不准就不建；`Unknown` 一律不重发；外部写入只经这里转交。

- `ExportParser`：在现有 pipeline 解析之外，把整封解析结果（来源、草稿、复核标志、结构问题）打包成 Flow 要的
  export，草稿逐条包成 `DraftRef`（属性透传到 pipeline 的政策对象，原有用法不变）。
- `MingdaoAdapter`：Flow 结果 → `PlanItem`。演练档以同意回复日为「今天」、平台同名命中只作对照目标；
  测试档以原始日期为基准判定后整体平移到今天（R8 按平移后的结束日期现查）；正式档按真实当天。
  `create` 先绑定本批存档链接再发一次；重启后凭台账里的 `values` 与 `approval_url` 还原拟写入值回读，
  还原不了返回 Failed（主路据此停写）。
- `ArchiveAdapter`：`ArchiveBatch` → `PublishBatch`，结果原样映射，不重试。
- `ReportAdapter`：主路事件 → 群汇报事件；演练汇总的不建原因归到 `report.BLOCK_REASONS` 固定类别。
"""

from __future__ import annotations

import copy
import hashlib
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from datetime import date, datetime, timezone
from typing import Any

from ..draft import DraftField, PackageRow
from ..feishu import report as R
from .flow import WHOLE
from .parsing import PipelineParser
from .ports import (
    ArchiveBatch, ArchiveOutcome, Built, Comparison, Created, DailyParseLimit, Deleted, DrillSummary, Failed,
    FieldComparison, Link, LoginDown, MailboxRebuilt, Match, Mismatch, Mode, NotApproved, NotBuilt, NotFound, Parsed,
    Plan, RoundsFailing, RoundsRecovered, SenderParseFailing,
    MINGDAO_BLOCKED, MINGDAO_BUILDABLE, MINGDAO_NOT_RUN, SIDE_MINGDAO, SIDE_PARSE,
    PlanItem, ReadFailing, ReadRecovered, ResultUnknown, StopWrite, TagInfo, TestDeleteResult, Unknown, name_key,
    shift_to_today,
)

_LOG = logging.getLogger(__name__)
MODE_NAMES = {Mode.DRYRUN: "演练", Mode.TEST: "测试", Mode.LIVE: "正式"}
DUPLICATE_REASON = "平台已有同名记录，未建单"
RESTORE_FAILED = "重启后无法还原拟写入值，按不一致处理"
# 台账里随条目保存、供重启后还原的内部键（演练产出不带）。
_WRITTEN, _TAGS, _CONTROL, _MODE = "_written", "_tags", "_approval_control", "_mode"


# ---------------------------------------------------------------- 解析

@dataclass(frozen=True, eq=False)
class DraftRef:
    """一条草稿：整封 export（Flow.plan 入参）、序号、pipeline 政策对象、解析草稿（存档取原文用）。"""

    export: Mapping[str, Any]
    index: int
    policy: Any
    parsed: Any = None

    def __getattr__(self, name: str) -> Any:
        # 透传到 pipeline 的政策对象（draft、validation 等），原有读法不变。
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.policy, name)


def build_export(text: str, drafts: Sequence[Any], full_review: bool) -> dict[str, Any]:
    """与 050 快照同一结构（mail/trial_cards）：单一正文来源块 + 草稿 to_dict + 复核标志 + 结构问题。"""
    # 0.6.4（G684）：060 主路不因模型报的结构问题整封拦下（Flow 的 order_material 照旧要求两项为空，规则本身不放宽），
    # 交给 Flow 的 export 两项置空，原值另存 `structure_review` 供核对；提示由主路写进每条「自动调整」。
    return {
        "sources": [{"id": "body", "source_id": "body", "start": 0, "text": text}],
        "drafts": [draft.to_dict() for draft in drafts],
        "requires_full_review": False,
        "structure_issues": [],
        "structure_review": {
            "requires_full_review": bool(full_review),
            "issues": [{"code": i.code, "policy_ids": i.policy_ids,
                        "span": i.span.model_dump(mode="json") if i.span else None}
                       for i in getattr(drafts, "structure_issues", ())],
        },
    }


class ExportParser:
    """ParserPort：沿用 PipelineParser 的判定，另把整封 export 挂在每条草稿上交给 MingdaoAdapter。"""

    def __init__(self, make_pipeline) -> None:
        self._make = make_pipeline

    def parse(self, text: str, today: date) -> Parsed:
        seen: list[tuple[Any, bool]] = []

        def make(on_review, day):
            def tee(drafts, policies, full):
                seen.append((drafts, full))
                on_review(drafts, policies, full)
            return self._make(tee, day)

        parsed = PipelineParser(make).parse(text, today)
        if parsed.failure or not parsed.drafts:
            return parsed
        drafts, full = seen[0]
        drafts_list = list(drafts or ())
        if len(drafts_list) != len(parsed.drafts):
            return Parsed((), failure="解析草稿与政策条数不一致")
        try:
            export = build_export(text, drafts, full)
        except Exception:
            return Parsed((), failure="解析结果无法打包")
        refs = tuple(DraftRef(export, index, policy, draft)
                     for index, (policy, draft) in enumerate(zip(parsed.drafts, drafts_list, strict=True)))
        return replace(parsed, drafts=refs)


    # ---- 0.6.4 模型补全 ----
    def snapshot(self, parsed: Parsed, index: int) -> dict[str, Any]:
        """本条现有字段值与待确认字段的候选（JSON 可序列化），交模型补全作输入。"""
        ref = parsed.drafts[index]
        draft = ref.policy.draft
        values, candidates = {}, {}
        for item in fields(draft):
            field = getattr(draft, item.name)
            if not isinstance(field, DraftField):
                continue
            if field.value is not None:
                values[item.name] = _jsonable(field.value)
            if field.uncertainty is not None and field.uncertainty.candidates:
                candidates[item.name] = [_jsonable(c.value) for c in field.uncertainty.candidates]
        return {"values": values, "candidates": candidates}

    def refill(self, parsed: Parsed, fills: Mapping[int, Mapping[str, tuple[Any, str]]], today: date) -> Parsed:
        """把补全值写回草稿（来源记为「模型补全」，无原文引文），对补过的条目重跑 pipeline 校验。
        明道云侧凭新 export 重新 plan，必填、格式与全部门禁照查。"""
        from .. import validate
        from .fill import model_fill_row

        refs = list(parsed.drafts)
        export = copy.deepcopy(refs[0].export)
        out = []
        for ref in refs:
            values = fills.get(ref.index) or {}
            policy = ref.policy
            if values:
                draft = policy.draft
                row = export["drafts"][ref.index]
                for name, (value, basis) in values.items():
                    draft = replace(draft, **{name: DraftField(value=_draft_value(name, value))})
                    model_fill_row(row, name, value, basis)
                facts = validate.ValidationFacts(tag_end_checked_downstream=True)
                (checked, result), = validate.validate_batch([(draft, facts)], today=today)
                policy = replace(policy, draft=checked, validation=result)
            out.append((ref, policy))
        refs2 = tuple(DraftRef(export, ref.index, policy, ref.parsed) for ref, policy in out)
        return replace(parsed, drafts=refs2)


def _jsonable(value: Any) -> Any:
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if is_dataclass(value):
        return asdict(value)
    return value


def _draft_value(name: str, value: Any) -> Any:
    if name == "packages" and isinstance(value, list):
        return [PackageRow(current_package=row["current_package"], gift_package=row.get("gift_package"))
                if isinstance(row, dict) else row for row in value]
    return value


# ---------------------------------------------------------------- 明道云

@dataclass(frozen=True, eq=False)
class Payload:
    """PlanItem.payload：Flow 的可建条目（不建时为 None）与对应草稿。"""

    item: Any
    ref: DraftRef | None = None


def _ctime(value: Any) -> datetime | None:
    from ..mingdao import create_order as O
    try:
        return O.utc(value, platform=True) if value else None
    except Exception:
        return None


def _tag_end(item: Any) -> date | None:
    """Flow 现查标签成功时带回的结束日期，取最晚一条（与 pipeline `_facts` 同口径）；拿不到返回 None。"""
    ends = getattr(item, "tag_ends", ()) or ()
    try:
        dates = [date.fromisoformat(str(end)[:10]) for _, end in ends]
    except (TypeError, ValueError):
        return None
    return max(dates) if dates else None


def _recheck_r8(item: Any) -> str | None:
    """R8 只由明道云侧判定（0.6.3 F1）：带用户标签的条目，用 Flow 现查到的标签结束日期核对拟写入的政策结束日期。
    现查结果里拿不到标签结束日期即不建（「R8 标签结束日期查不到」），标签结束日期早于政策结束日期即不建。
    解析侧不再产出「标签最晚结束日期尚未确认」占位；这里是 Flow 现查（web_tags 已判 R8）之后的再次核对，
    替换的 tag_lookup 不带回日期时同样拦下，不因此放宽。"""
    from ..mingdao import flow as F

    values = getattr(item, "values", None) or {}
    if not (values.get("user_tags") or getattr(item, "tags", ())):
        return None
    latest = _tag_end(item)
    if latest is None:
        return F.R8_TAG_END_UNKNOWN
    try:
        end = date.fromisoformat(str(values.get("end_date"))[:10])
    except (TypeError, ValueError):
        return F.R8_TAG_END_UNKNOWN
    return F.R8_TAG_END_EARLIER if end > latest else None


_CODE = re.compile(r"[A-Za-z0-9_]{1,64}")
WHOLE_FIELD = "*"


def _issue_codes(ref: Any, field: str) -> list[str]:
    """待确认字段的解析 issue 码（固定代码，不含原文）；取不到时记 uncertain。"""
    results = getattr(getattr(ref, "parsed", None), "field_results", None) or {}
    result = results.get(field) if isinstance(results, Mapping) else None
    codes = [code for code in getattr(result, "issues", ()) or () if isinstance(code, str) and _CODE.fullmatch(code)]
    return codes or ["uncertain"]


def _precheck(ref: Any, mode: Mode) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    """pipeline 校验结果（与 050 出卡同口径）：校验未完成、解析错误或待确认字段即不建。测试档目标是历史申请，
    校验以真实当天判日期会全部过期，故测试档只用 Flow 的建单门禁（R1 按原始日期、R8 按平移后日期）。
    返回（给人看的原因，解析侧 (字段名, issue 码) 列表）；R8 标签结束日期不在这里判（0.6.3 F1）。"""
    if mode is Mode.TEST:
        return None, ()
    policy = getattr(ref, "policy", None)
    if policy is None or not hasattr(policy, "validation"):
        return None, ()
    if policy.validation is None:
        return "校验未完成，字段不全或不确定", ((WHOLE_FIELD, "validation_incomplete"),)
    try:
        errors = [(e.field, e.rule) for e in policy.parsing_errors()]
        uncertain = list(policy.draft.uncertain_fields())
    except Exception:
        return "校验结果无法读取，字段不全或不确定", ((WHOLE_FIELD, "validation_unreadable"),)
    pairs = [(str(field), str(rule) if _CODE.fullmatch(str(rule)) else "rule") for field, rule in errors]
    pairs += [(field, code) for field in uncertain for code in _issue_codes(ref, field)]
    fields = list(dict.fromkeys(field for field, _ in pairs))
    if fields:
        return "字段不全或不确定：" + "、".join(fields), tuple(dict.fromkeys(pairs))
    return None, ()


@dataclass(frozen=True)
class _Layers:
    """一条的分层原因（F2）：解析侧原因与码、明道云侧状态与原因、测试档口径可建。"""

    parse_reason: str | None = None
    parse_reasons: tuple[tuple[str, str], ...] = ()
    mingdao_status: str = MINGDAO_NOT_RUN
    mingdao_reason: str | None = None
    buildable_test: bool = False

    def side(self) -> str | None:
        if self.parse_reason is not None:
            return SIDE_PARSE
        return SIDE_MINGDAO if self.mingdao_status == MINGDAO_BLOCKED else None


class MingdaoAdapter:
    """MingdaoPort → mingdao.flow.Flow。flow 由装配处构造；测试用替身须有同名方法。"""

    def __init__(self, flow: Any) -> None:
        self.flow = flow
        self._hits: dict[str, set[str]] = {}

    def ready(self) -> bool:
        """明道云登录有效性（审核 #5b）：Flow 没有 ready 时视为可用。"""
        check = getattr(self.flow, "ready", None)
        return True if check is None else bool(check())

    # ---- 判定 ----
    def plan(self, drafts, mode, country, today, original_dates=()) -> Plan:
        from ..mingdao import flow as F

        mode = Mode(mode)
        refs = list(drafts)
        exports = {id(getattr(r, "export", None)) for r in refs}
        if not refs or not all(isinstance(r, DraftRef) for r in refs) or len(exports) != 1:
            return Plan(tuple(self._blocked(i, None, "解析结果结构异常，未建单", layers=_Layers(
                "解析结果结构异常，未建单", ((WHOLE_FIELD, "structure"),))) for i in range(len(refs))), country)
        export = refs[0].export
        originals = tuple(tuple(pair) for pair in original_dates)
        if mode is Mode.TEST:
            if len(originals) != len(refs) or any(not start or not end for start, end in originals):
                return Plan(tuple(self._blocked(i, r, "测试单原始起止日期缺失，不能平移", layers=_Layers(
                    "测试单原始起止日期缺失，不能平移", ((WHOLE_FIELD, "original_dates"),)))
                    for i, r in enumerate(refs)), country)
            # 以最早的原始开始日期为判定基准：R1 不改写任何一条，之后逐条整体平移到真实当天（G622）。
            basis = min(date.fromisoformat(start) for start, _ in originals)
        else:
            basis = today
        with self._clock(basis), self._shift_hook(mode, originals, today), self._drill_dedupe(mode):
            results = list(self.flow.plan(export, MODE_NAMES[mode], country))
        if len(results) != len(refs):
            return Plan(tuple(self._blocked(i, r, "建单判定条数与草稿不一致，未建单", layers=_Layers(
                *_precheck(r, mode), mingdao_status=MINGDAO_BLOCKED, mingdao_reason="建单判定条数与草稿不一致，未建单"))
                for i, r in enumerate(refs)), country)
        items = []
        for index, (ref, result) in enumerate(zip(refs, results, strict=True)):
            # F2：两侧原因都留痕；最终原因仍是解析侧优先（群汇报归类口径不变）。
            parse_reason, parse_codes = _precheck(ref, mode)
            if isinstance(result, F.Buildable):
                flow_reason = _recheck_r8(result.item)
                test_ok = flow_reason is None
            else:
                # 0.6.4：已验证组合清单取消，测试档口径与正式档口径一致（buildable_test 与 buildable 同值）。
                flow_reason = getattr(result, "reason", None) or "建单判定结果无法识别"
                test_ok = False
            layers = _Layers(parse_reason, parse_codes, MINGDAO_BLOCKED if flow_reason else MINGDAO_BUILDABLE,
                             flow_reason, buildable_test=parse_reason is None and test_ok)
            if isinstance(result, F.Buildable) and flow_reason is None and parse_reason is None:
                items.append(self._buildable(index, ref, result, mode, country, today, originals, layers))
            else:
                reason = parse_reason or flow_reason
                if parse_reason is None and mode is not Mode.DRYRUN and reason == DUPLICATE_REASON:
                    # Flow 把同名查重放在最后：命中即其他条件都已满足；主路按 duplicate 判不建。
                    items.append(self._blocked(index, ref, reason, result, buildable=True, duplicate=True,
                                               layers=replace(layers, buildable_test=True)))
                else:
                    items.append(self._blocked(index, ref, reason, result, layers=layers))
        return Plan(tuple(items), country)

    def _blocked(self, index, ref, reason, result=None, *, buildable=False, duplicate=False,
                 layers: _Layers | None = None) -> PlanItem:
        policy = getattr(ref, "policy", None)
        draft = getattr(policy, "draft", None)
        name = getattr(result, "name", None) or _field(draft, "policy_name") or f"条目 {index + 1}"
        layers = layers or _Layers(mingdao_status=MINGDAO_BLOCKED, mingdao_reason=reason)
        return PlanItem(
            key=str(index), name=name, country=None, policy_type=_field(draft, "policy_type"),
            benefit_type=_field(draft, "benefit_type"), values={}, buildable=buildable, duplicate=duplicate,
            reason_code=None if buildable else reason, reason=None if buildable else reason,
            payload=Payload(None, ref), existing_same_tag=tuple(tuple(e) for e in getattr(result, "existing", ())),
            draft_index=index, parse_reasons=layers.parse_reasons, mingdao_status=layers.mingdao_status,
            mingdao_reason=layers.mingdao_reason, reason_side=layers.side(), buildable_test=layers.buildable_test)

    def _buildable(self, index, ref, result, mode, country, today, originals, layers: _Layers) -> PlanItem:
        item = result.item
        shift = start = end = None
        if mode is Mode.TEST:
            start, end = originals[index]
            new_start, new_end, shift = shift_to_today(start, end, today)
            # Flow 已在全部现查之前换成平移后的日期（审核 #2）；拟写入值不是平移后日期即不建。
            # 0.6.4.1（G690）：平移后结束日期晚于标签结束日时，Flow 已截到最早的标签结束日，按截断值核对。
            ends = [str(e)[:10] for _, e in (getattr(item, "tag_ends", ()) or ())]
            capped = new_end if not ends or new_end is None or new_end <= min(ends) else min(ends)
            if item.values.get("start_date") != new_start or item.values.get("end_date") != capped:
                reason = "测试单日期未按平移后日期判定，未建单"
                return self._blocked(index, ref, reason, layers=replace(
                    layers, mingdao_status=MINGDAO_BLOCKED, mingdao_reason=reason, buildable_test=False))
        values = {k: v for k, v in item.values.items()}
        if mode is not Mode.DRYRUN:
            values.update({_WRITTEN: [dict(cell) for cell in item.controls], _TAGS: [list(t) for t in item.tags],
                           _CONTROL: item.approval_control, _MODE: item.mode})
        duplicate = mode is Mode.DRYRUN and bool(self._hits.get(name_key(item.name)))
        return PlanItem(
            key=str(index), name=item.name, country=country, policy_type=item.values.get("policy_type"),
            benefit_type=item.values.get("benefit_type"), values=values, buildable=True, duplicate=duplicate,
            payload=Payload(item, ref), company=item.company,
            tags=tuple(TagInfo(name, _ctime(created)) for name, created in item.tag_created),
            shift_days=shift, original_start=start, original_end=end,
            existing_same_tag=tuple(tuple(e) for e in result.existing_same_tag), draft_index=index,
            adjustments=tuple(getattr(item, "adjustments", ()) or ()), parse_reasons=layers.parse_reasons,
            mingdao_status=MINGDAO_BUILDABLE, buildable_test=True)

    @contextmanager
    def _clock(self, day: date):
        original = self.flow.clock
        moment = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc).timestamp()
        self.flow.clock = lambda: moment
        try:
            yield
        finally:
            self.flow.clock = original

    @contextmanager
    def _shift_hook(self, mode: Mode, originals, today: date):
        """测试档（G622、审核 #2）：Flow 在 order_fields 之后、任何依赖生效日的现查（标签 R8、资费）之前，
        把本条起止日期整体平移到今天起算；本条日期不是登记的原始日期即不建。"""
        if mode is not Mode.TEST:
            yield
            return
        from ..mingdao import flow as F

        def shift(index, start, end):
            if not (0 <= index < len(originals)) or (start, end) != tuple(originals[index]):
                raise F.Missing("测试单平移基准与草稿原始日期不一致，未建单")
            new_start, new_end, _ = shift_to_today(start, end, today)
            return new_start, new_end

        original = getattr(self.flow, "shift_dates", None)
        self.flow.shift_dates = shift
        try:
            yield
        finally:
            self.flow.shift_dates = original

    @contextmanager
    def _drill_dedupe(self, mode: Mode):
        """演练档：平台同名命中不算拦截，是人工配置的对照目标（G602）。查重仍照常发只读查询，命中记下供对照，
        对 Flow 返回空以拿到拟写入值。"""
        if mode is not Mode.DRYRUN:
            yield
            return
        original = self.flow._api
        hits = self._hits

        class _Api:
            def __init__(self, api):
                self._api = api

            def __getattr__(self, name):
                return getattr(self._api, name)

            def find(self, variant, **kwargs):
                found = list(self._api.find(variant, **kwargs))
                hits.setdefault(name_key(variant), set()).update(sid.lower() for sid in found)
                return []

        self.flow._api = lambda client: _Api(original(client))
        try:
            yield
        finally:
            del self.flow._api

    # ---- 0.6.4 模型补全的输入：同公司历史政策与 #225 清单 ----
    def history(self, item: PlanItem, country: str | None, fields: Sequence[str]):
        """只读：返回 (同公司同类型最近一条已配置完成政策的对应字段值, #225 清单本公司本组合条目)。拿不到给空。"""
        ref = getattr(item.payload, "ref", None)
        lookup = getattr(self.flow, "history_values", None)
        if ref is None or lookup is None or not country:
            return {}, {}
        return lookup(ref.export, ref.index, country, tuple(fields))

    def history_packages(self, item: PlanItem, country: str | None, today: date | None = None):
        """0.9.0（#270 S-1-1）只读：同公司同类型最近一条「配置完成」政策的节目包行（判定日之前创建、去掉专用包），
        交 approval/fill.run_expansion 作多包展开的历史依据。只转发 Flow 的只读方法，没有任何写路径；拿不到给 None。"""
        ref = getattr(item.payload, "ref", None)
        lookup = getattr(self.flow, "history_packages", None)
        if ref is None or lookup is None or not country:
            return None
        return lookup(ref.export, ref.index, country, today)

    # ---- 写入 ----
    def create(self, item: PlanItem, approval_url: str | None):
        from ..mingdao import flow as F

        target = getattr(item.payload, "item", None)
        if target is None:
            return Failed("条目缺少拟写入值，未建")
        try:
            bound = self.flow.bind_approval(target, approval_url)
        except Exception as error:
            return Failed(str(error) or "本批存档链接无效，未建")
        result = self.flow.create(bound)
        if isinstance(result, F.Created):
            return Created(result.record_id)
        if isinstance(result, F.Failed):
            return Failed(result.reason)
        return Unknown(getattr(result, "reason", "") or "建单结果未知")

    def _restore(self, item: PlanItem):
        """回读对象：有 payload 时用它；重启后凭台账里的 values、name 与 approval_url 还原。"""
        from ..mingdao import flow as F

        target = getattr(item.payload, "item", None)
        if target is None:
            values = dict(item.values or {})
            written, tags, control, mode = (values.pop(k, None) for k in (_WRITTEN, _TAGS, _CONTROL, _MODE))
            if not (isinstance(written, list) and written and isinstance(control, str) and control
                    and isinstance(tags, list) and mode in MODE_NAMES.values()):
                return None
            try:
                target = F.Item(index=item.draft_index or 0, policy_id=None, name=item.name,
                                company=item.company or "", mode=mode,
                                controls=tuple(dict(cell) for cell in written), preview=(), values=values,
                                approval_control=control, tags=tuple(tuple(t) for t in tags))
            except Exception:
                return None
        if not target.approval_bound:
            if not item.approval_url:
                return None
            try:
                target = self.flow.bind_approval(target, item.approval_url)
            except Exception:
                return None
        return target

    def readback(self, record_id: str, item: PlanItem):
        from ..mingdao import flow as F

        target = self._restore(item)
        if target is None:
            return Failed(RESTORE_FAILED)
        result = self.flow.readback(record_id, target)
        if isinstance(result, F.Match):
            return Match()
        if isinstance(result, F.Mismatch):
            return Mismatch(tuple(result.fields) or ("回读未完成",))
        return Failed("回读结果无法识别")

    def delete_test(self, record_id: str, ledger_name: str):
        from ..mingdao import flow as F

        result = self.flow.delete_test(record_id, ledger_name)
        if isinstance(result, F.Deleted):
            return Deleted()
        if isinstance(result, F.Failed):
            return Failed(result.reason)
        return Unknown(getattr(result, "reason", "") or "删除结果未知")

    # ---- 只读 ----
    def _find(self, name: str) -> set[str]:
        from ..mingdao import flow as F

        found: set[str] = set()
        with self.flow._client() as client:
            api = self.flow._api(client)
            for variant in F.name_variants(name):
                found.update(sid.lower() for sid in api.find(variant, fold=F.name_key, require_page_signal=True))
        return found

    def lookup(self, item: PlanItem):
        try:
            found = self._find(item.name)
        except Exception:
            return Unknown("按名称回读未确认")
        if not found:
            return NotFound()
        return Created(next(iter(found))) if len(found) == 1 else Unknown("同名记录不唯一")

    def compare_existing(self, item: PlanItem):
        """演练对照：plan 时同名查询命中的唯一记录，逐字段比较拟写入值（只读）。"""
        from ..mingdao import create_order as O

        hits = self._hits.get(name_key(item.name)) or set()
        target = getattr(item.payload, "item", None)
        if not hits:
            return NotFound()
        if len(hits) != 1:
            return Failed("同名记录不唯一")
        record_id = next(iter(hits))
        flow = self.flow
        fields = flow.config["fields"]
        skipped = set(flow.flow.get("workflow_filled", [])) | {getattr(target, "approval_control", None)}
        try:
            with flow._client() as client:
                api = flow._api(client)
                raw = api.read(record_id)
                if raw is O._MISSING:
                    return NotFound()
                cells = api.detail(raw, record_id)
                name_control = flow.config["official"]["search"]["name_control"]
                existing_name = cells.get(name_control)
                compared = []
                for cell in getattr(target, "controls", ()):
                    control = cell["controlId"]
                    if control in skipped:
                        continue
                    spec = fields[control]
                    key = spec.get("draft") or spec.get("label") or control
                    actual = cells.get(control, O._NO_CELL)
                    planned = target.values.get(key, cell["value"]) if spec.get("draft") else cell["value"]
                    if actual is O._NO_CELL:
                        compared.append(FieldComparison(key, "missing", planned, None))
                        continue
                    same = flow._same(api, record_id, cell, actual, spec, target)
                    compared.append(FieldComparison(key, "same" if same else "different", planned, actual))
        except Exception:
            return Failed("对照记录读取未确认")
        return Comparison(record_id, tuple(compared),
                          existing_name=existing_name if isinstance(existing_name, str) else None)


def _field(draft: Any, name: str) -> str | None:
    value = getattr(getattr(draft, name, None), "value", None)
    return value if isinstance(value, str) else None


# ---------------------------------------------------------------- 存档

_COLUMN_LINE = re.compile(r"([^：:\r\n]+)[：:][ \t]*([^\r\n]*)")


ARCHIVE_SEE_SOURCE = "见原文"


def archive_columns(parsed: Any, body: str):
    """存档五列（活动周期、每个标签的用户数、政策内容、使用场景、标签名称）取本条原文段内带列名的值。
    0.6.4.2（G693）：某列值之后、下一个列名之前的非空行（续行）并入上一列；列名后为空时取其后续行；
    组末缺列填「见原文」并标注本条列值由解析结果填写。段落取不到或同组重复列时 raise ValueError，
    由 archive_policy 降级用解析字段填写。"""
    from ..draft import SourceExcerpt
    from ..feishu.archive import _FIELDS, ArchivePolicy

    span = parsed.source_span
    if not span or not 0 <= span[0] < span[1] <= len(body):
        raise ValueError
    groups, group, current = [], {}, None
    for line in re.finditer(r"[^\r\n]+", body[span[0]:span[1]]):
        text, offset = line[0], span[0] + line.start()
        match = _COLUMN_LINE.fullmatch(text)
        field = match[1].strip() if match else None
        if field in _FIELDS:
            if field in group:
                raise ValueError
            value = match[2]
            group[field] = SourceExcerpt(text=value, start=offset + match.start(2)) if value.strip() else None
            current = field
            if set(group) == set(_FIELDS):
                groups.append(group)
                group = {}
        elif current is not None and text.strip():
            target = groups[-1] if not group and groups else group
            if current not in target:
                continue
            quote = target[current]
            begin = quote.start if quote is not None else offset
            target[current] = SourceExcerpt(text=body[begin:offset + len(text)], start=begin)
    if group:
        groups.append(group)
    if not groups:
        raise ValueError
    derived = False
    filled = []
    for item in groups:
        row = {}
        for field in _FIELDS:
            quote = item.get(field)
            if quote is None:
                quote, derived = SourceExcerpt(text=ARCHIVE_SEE_SOURCE), True
            row[field] = quote
        filled.append(row)
    return ArchivePolicy(_kind(parsed), tuple(filled), derived=derived)


def _value(parsed: Any, name: str):
    return getattr(getattr(parsed, name, None), "value", None)


def _kind(parsed: Any) -> str:
    kind = _value(parsed, "policy_type")
    return kind if kind in ("定向政策", "公开政策") else "定向政策"


def archive_fallback(parsed: Any):
    """0.6.4.2（G693）降级：本条原文段落取不到时，五列由已解析字段填写，取不到的列填「见原文」；
    存档里标注「本条列值由解析结果填写，请以原文为准」。值同样过遮盖与出口比对（feishu/archive）。"""
    from ..draft import SourceExcerpt
    from ..feishu.archive import ArchivePolicy

    def text(value: Any) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else None

    start, end = text(_value(parsed, "start_date")), text(_value(parsed, "end_date"))
    tags = _value(parsed, "user_tags")
    tags = [t.strip() for t in tags if isinstance(t, str) and t.strip()] if isinstance(tags, list) else []
    values = {
        "活动周期": f"{start} 至 {end}" if start and end else None,
        "每个标签的用户数": None,
        "政策内容": text(_value(parsed, "policy_name")),
        "使用场景": text(_value(parsed, "user_scope")),
        "标签名称": "、".join(tags) or None,
    }
    group = {field: SourceExcerpt(text=value or ARCHIVE_SEE_SOURCE) for field, value in values.items()}
    return ArchivePolicy(_kind(parsed), (group,), derived=True)


def archive_policy(parsed: Any, body: str):
    try:
        return archive_columns(parsed, body)
    except Exception:
        return archive_fallback(parsed)


class ArchiveAdapter:
    """ArchivePort → feishu.archive.publish。结果原样映射：Failed 为确证未写，Unknown 为可能已写、不得重做。"""

    def __init__(self, config: Mapping[str, str], *, sensitive_values: Sequence[str] = (), transport: Any = None,
                 publish: Callable[..., Any] | None = None, now: Callable[[], datetime] | None = None) -> None:
        from ..feishu import archive as A

        self.config = config
        self.sensitive = tuple(v for v in sensitive_values if v)
        self.transport = transport
        self._publish = publish or A.publish
        self.now = now or (lambda: datetime.now(timezone.utc))

    def publish(self, batch: ArchiveBatch, test: bool):
        from ..feishu import archive as A

        refs: dict[int, Any] = {}
        for item in batch.items:
            ref = getattr(item.payload, "ref", None)
            if ref is not None:
                refs.setdefault(ref.index, ref)
        country = next((item.country or item.company for item in batch.items if item.country or item.company), None)
        if not refs:
            return Failed("material_refs")
        if country is None:
            return Failed("material_country")
        try:
            policies = tuple(archive_policy(refs[index].parsed, batch.application_text) for index in sorted(refs))
        except Exception:
            return Failed("material_columns")
        material = A.PublishBatch(
            version=hashlib.sha256(batch.application_id.encode()).hexdigest()[:16],
            utc_date=self.now().date(), country=country, body=batch.application_text, policies=policies,
            attachments_resolved=True)
        result = self._publish(material, test, config=self.config, transport=self.transport,
                               sensitive_values=self.sensitive)
        if isinstance(result, A.Link):
            return Link(result.url)
        if isinstance(result, A.Failed):
            return Failed(f"{result.stage}:{result.reason}")
        return Unknown(f"{getattr(result, 'stage', '')}:{getattr(result, 'reason', '')}")


# ---------------------------------------------------------------- 汇报

# 不建原因 → report.BLOCK_REASONS 固定类别；按顺序取第一条命中。原因文字来自 Flow / create_order / 主路的固定文案。
_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("申请含附件", ("申请含附件",)),
    ("邮件读不出", ("邮件读不出", "没有可读正文")),
    ("头部读不出", ("头部读不出",)),
    ("切不准", ("切不准", "没有分隔")),
    ("存档失败或结果未知", ("存档",)),
    ("停写中", ("停写",)),
    # 0.8.0（#259 S-1-6，approval/guard.py）：演练 P0 防护，先于「节目包」「字段」等宽泛词归类。
    ("需人工确认取值", ("其他包也适用", "多档充值", "同类条目不一致")),
    ("跨国", ("跨国", "跨公司", "与整封不一致", "国家不明")),
    ("公司不确定", ("公司不确定",)),
    ("缺标签", ("缺标签", "_image 影子", "标签不唯一", "缺标签结束日期", "标签结束日期查不到")),
    ("平台已有同名", ("平台已有同名",)),
    ("申请内重名", ("同一申请内有重名", "申请内有重名")),
    ("组合未验证", ("尚未经真实回读验证", "组合")),
    ("互斥组为否转人工", ("互斥组",)),
    ("触发次数或生效倍数不符", ("触发次数", "生效倍数", "多买多送")),
    ("非定向政策", ("定向政策", "政策类型与用户标签不一致")),
    ("适用条件", ("不适用", "适用情况", "适用条件", "用户范围")),
    ("本国缺配置", ("本公司缺", "本条缺", "照抄来源", "节目包", "资费", "公司ID", "公司表", "网页只读客户端",
                "历史政策", "同标签", "升包任务", "选项")),
    ("业务规则未通过", ("R1", "R7", "R8", "开始日期", "结束日期", "平移")),
    ("字段不全或不确定", ("字段", "缺少", "待确认", "待核", "不确定", "需人工", "未确认", "校验", "解析")),
)


def block_category(reason: str | None) -> str:
    text = reason or ""
    for category, needles in _CATEGORIES:
        if any(needle in text for needle in needles):
            return category
    return R.OTHER_REASON


_APP_FAILURES = {"attachments": "申请含附件", "unreadable": "邮件读不出", "no_separation": "切不准",
                 "no_body": "邮件读不出", "parse_failed": "字段不全或不确定", "plan_failed": R.OTHER_REASON,
                 "no_reply_time": R.OTHER_REASON}


def drill_summary(stats: Mapping[str, Any]) -> R.DrillSummary:
    """summary.json（approval/README.md）→ 群里唯一一条演练汇总：只放国家、类型名称与计数。"""
    replies = stats.get("replies", {})
    reasons: dict[str, int] = {}

    def add(category: str, count: int) -> None:
        if count:
            reasons[category] = reasons.get(category, 0) + count

    for bucket in stats.get("by_country", {}).values():
        for reason, count in bucket.get("reasons", {}).items():
            add(block_category(reason), count)
    for status, count in stats.get("applications", {}).get("failed", {}).items():
        add(_APP_FAILURES.get(status, R.OTHER_REASON), count)
    add("邮件读不出", replies.get("unreadable", 0))
    add("切不准", replies.get("cut_uncertain", 0))
    combos = []
    for key, bucket in stats.get("by_combo", {}).items():
        policy, _, benefit = key.partition(" × ")
        combos.append((policy, benefit, bucket["buildable"], bucket["items"]))
    return R.DrillSummary(
        replayed=int(replies.get("logical", 0)), unmatched=int(replies.get("unmatched", 0)),
        by_country=tuple((country, b["buildable"], b["items"]) for country, b in stats.get("by_country", {}).items()),
        by_combo=tuple(combos), block_reasons=tuple(reasons.items()),
        cap_reached=bool(stats.get("limit_reached")), remaining=int(stats.get("remaining", 0)),
        preface=str(stats.get("preface") or ""),
        buildable_test=int(stats.get("totals", {}).get("buildable_test", 0)))


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class ReportAdapter:
    """ReportPort → feishu.report.Reporter。record_url 把记录 ID 变成群里可点的明道云链接。"""

    def __init__(self, reporter: Any, record_url: Callable[[str], str], mode: Mode | str | None = None) -> None:
        self.reporter = reporter
        self.record_url = record_url
        self.mode = Mode(mode) if mode is not None else None
        self._archives: dict[str, str] = {}

    def convert(self, event: Any):
        match event:
            case ArchiveOutcome():
                if event.outcome == "published" and event.url:
                    self._archives[event.application_id] = event.url
                    return None
                if event.outcome == "unknown":
                    return R.ResultUnknown(stage="存档", detail="本批不建，不重做")
                return None  # 存档失败：主路随后逐条公告「存档失败，本批不建」
            case Built():
                url = self.record_url(event.record_id)
                notes = dict(shift_days=event.shift_days, original_start=event.original_start or "",
                             original_end=event.original_end or "", adjustments=tuple(event.adjustments))
                if event.test:
                    return R.TestOrder(name=event.name, created=True, url=url, deleted=None,
                                       record_id=event.record_id, **notes)
                # 0.6.4：固定文案「已判同意」后附新写部分（遮盖邮箱地址，再过出口比对），由人工在提交前核对。
                return R.Created(items=(R.CreatedItem(event.name, url, event.record_id),),
                                 archive_url=self._archives.get(event.application_id, ""), approved=True,
                                 reply=_authored(event.authored), **notes)
            case NotBuilt():
                return R.Unbuilt(items=tuple(R.UnbuiltItem(name, reason) for name, reason in event.reasons),
                                 approved=event.authored is not None, reply=_authored(event.authored),
                                 notify=self._notify(event))
            case ResultUnknown():
                lookup = event.lookup or "unknown"
                if lookup.startswith("found:"):
                    detail = "按名称回读一次：找到记录 " + self.record_url(lookup.removeprefix("found:"))
                else:
                    detail = "按名称回读一次：" + ("未找到同名记录" if lookup == "not_found" else "未确认")
                return R.ResultUnknown(stage="建单", name=event.name, detail=detail)
            case StopWrite():
                return R.WrongWriteHalt(name=event.name, url=self.record_url(event.record_id),
                                        mismatched=tuple(event.fields), record_id=event.record_id)
            case TestDeleteResult():
                deleted = event.outcome == "deleted"
                return R.TestOrder(name=event.name, created=True, url=self.record_url(event.record_id),
                                   deleted=deleted, reason="" if deleted else (event.reason or "删除结果未知"),
                                   record_id=event.record_id)
            case NotApproved():
                return R.NotApproved(reason=event.reason)
            case ReadFailing():
                return R.ReadFailing(since=_iso(event.since))
            case ReadRecovered():
                return R.ReadRecovered(since=_iso(event.since), until=_iso(event.until))
            case MailboxRebuilt():
                return R.UidValidityChanged(rebuilt=True)
            case DailyParseLimit():
                return R.ParseLimitExceeded(day=event.day, limit=event.limit)
            case DrillSummary():
                return drill_summary(event.stats)
            case LoginDown():
                return R.LoginDown()
            case RoundsFailing():
                return R.RoundsFailing(event.count)
            case RoundsRecovered():
                return R.RoundsRecovered(event.count)
            case SenderParseFailing():
                return R.SenderParseFailing(event.parsed, event.total)
        raise TypeError("未登记的主路事件")

    def _notify(self, event: NotBuilt) -> bool:
        """6.5：测试档逐条不建属「测试单建单结果」，不 @；整封交人工（同意回复无法处理）与存档失败照常 @。"""
        if self.mode is not Mode.TEST:
            return True
        return any(name == WHOLE or "存档" in reason for name, reason in event.reasons)

    def report(self, event: Any) -> bool:
        """返回群消息是否已发出（不发群的事件视为已处理，返回 True）。"""
        group = self.convert(event)
        if group is None:
            return True
        result = self.reporter.report(group)
        if result != "sent":
            _LOG.warning("approval_group_report result=%s kind=%s", result, type(group).__name__)
        return result == "sent"


def _authored(text: str | None) -> str:
    """0.6.4：判为同意的汇报在「邮件审批：已判同意」后附新写部分，先遮盖邮箱地址；Reporter 另做遮盖与出口比对。"""
    from .redact import redact

    return redact(text).strip() if text else ""


def record_url_factory(config: Mapping[str, str]) -> Callable[[str], str]:
    """明道云记录链接：MINGDAO_BASE_URL/app/<应用>/<工作表>/<视图>/row/<记录 ID>；配置不全时只给记录 ID。"""
    parts = [config.get(key, "").strip().strip("/") for key in
             ("MINGDAO_BASE_URL", "MINGDAO_APP_ID", "MINGDAO_WORKSHEET_ID", "MINGDAO_VIEW_ID")]

    def url(record_id: str) -> str:
        if all(parts):
            base, app, worksheet, view = parts
            return f"{base}/app/{app}/{worksheet}/{view}/row/{record_id}"
        return f"记录 {record_id}"

    return url
