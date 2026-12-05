"""模型补全（0.6.4，Trace #221，产品负责人 2026-12-04 确认「同意全部放宽」，G673 / G676）。

解析侧或明道云侧判为「字段不全或不确定 / 待确认 / 保守项」的条目，交模型结合申请原文（已遮盖地址）、
同公司历史政策的对应字段（现查）与 #225 清单默认值补全，每个字段给出取值和一句依据。
补全后由主路重新走必填与格式校验和全部明道云侧门禁（建单前置、同名查重、R7、R8 等），仍不通过的交人工。

- `fill_fields`：从不建条目的分层原因里取出可补字段；有不可补的原因（整封结构、缺标签、R8、同名等）返回空。
- `accept`：只收请求过的字段，值非空、依据非空；入口限制字段（互斥组、触发次数、生效倍数）的取值与原文候选
  冲突时不收（R7：原文明确为「否」仍转人工）。依据里不得夹带申请原文。
- `ModelFiller`：FillPort 的模型实现，沿用解析的 Anthropic 配置；回复是一个 JSON 对象。
- 0.9.0（Trace #270 S-1-1）节目包适用范围与充值档：原文出现范围用语或多个时长时（approval/guard.py 的触发），
  对本来会建的条目整封调用一次模型（`ModelFiller.expand`，提示为 fill-prompt.md 的第二部分），逐条给出适用范围、
  展开后的完整节目包行与充值档，并附原文引句；同公司同类型最近一条「配置完成」政策的节目包行由程序现查后一并给模型。
  `run_expansion` 交 guard.evaluate 硬校验，通过的写回草稿（来源记「模型补全」）并重新走明道云侧全部门禁。
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from .ports import (
    MINGDAO_BLOCKED, Failed, Filled, FillRequest, PlanItem, Unknown,
)

_LOG = logging.getLogger(__name__)
WHOLE_FIELD = "*"
# 不交模型补的字段：国家（跨国整封不建）、任务审批链接（取本批存档）。
NOT_FILLABLE = frozenset({"country", "approval_url"})
# R7 与入口限制：原文给了候选时，补全值须在候选之内，否则仍交人工。
ENTRY_FIELDS = frozenset({"maintain_mutual_exclusion_group", "trigger_once", "effective_multiplier"})
DOWNGRADE = "cancel_on_downgrade"
MODEL_SOURCE = "模型补全"   # 草稿字段来源：模型补全（create_order.order_evidence 认这一来源）
F6_BASIS = "同公司历史政策取值"
_MINGDAO_FIELD = (
    re.compile(r"缺少优惠字段 ([a-z_]+)"),
    re.compile(r"草稿缺少必填字段 ([a-z_]+)"),
    re.compile(r"草稿字段 ([a-z_]+) 缺少可核证据"),
    re.compile(r"优惠字段 ([a-z_]+) 适用情况待确认"),
)
_MINGDAO_PHRASES = (
    ("降包用户取消优惠", DOWNGRADE),
    ("影子版本", "user_tags"),
    ("含适用条件", "user_scope"),
)
BASIS_LIMIT = 60
BASIS_QUOTED = "模型判断（依据含申请原文，已省略）"


def mingdao_field(reason: str | None) -> str | None:
    text = reason or ""
    for pattern in _MINGDAO_FIELD:
        match = pattern.search(text)
        if match:
            return match.group(1)
    for phrase, field in _MINGDAO_PHRASES:
        if phrase in text:
            return field
    return None


def fill_fields(item: PlanItem) -> tuple[str, ...]:
    """不建条目里可交模型补全的字段；不可补（含整封原因、同名、明道云前置缺失、R8 等）返回空。"""
    if item.buildable or item.duplicate:
        return ()
    fields = [field for field, _ in item.parse_reasons]
    if WHOLE_FIELD in fields:
        return ()
    if item.mingdao_status == MINGDAO_BLOCKED:
        # 明道云侧另有不可补的原因（缺标签、R8、前置缺失等）：补了也建不成，不花模型调用。
        field = mingdao_field(item.mingdao_reason)
        if field is None:
            return ()
        fields.append(field)
    elif not fields:
        return ()
    fields = [field for field in dict.fromkeys(fields) if field not in NOT_FILLABLE]
    return tuple(fields)


def safe_basis(basis: Any, text: str) -> str | None:
    """依据只留一句（截断），夹带申请原文（任意 8 字连续片段）时整句替换，群汇报不写申请原文。"""
    if not isinstance(basis, str) or not basis.strip():
        return None
    basis = " ".join(basis.split())[:BASIS_LIMIT]
    compact = "".join(text.split())
    plain = "".join(basis.split())
    if any(plain[i:i + 8] in compact for i in range(0, max(len(plain) - 7, 0))):
        return BASIS_QUOTED
    return basis


def accept(result: Any, request: FillRequest) -> dict[str, tuple[Any, str]]:
    if not isinstance(result, Filled):
        return {}
    accepted: dict[str, tuple[Any, str]] = {}
    for name in request.missing:
        pair = (result.values or {}).get(name)
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            continue
        value, basis = pair
        basis = safe_basis(basis, request.text)
        if value is None or value == "" or value == [] or basis is None:
            continue
        candidates = (request.candidates or {}).get(name) or []
        if name in ENTRY_FIELDS and candidates and value not in candidates:
            continue
        accepted[name] = (value, basis)
    return accepted


def model_fill_row(row: dict, name: str, value: Any, basis: str) -> None:
    """把一个补全值写进整封 export 的一条草稿：字段值无原文引文，field_results 来源记为「模型补全」。"""
    if isinstance(row.get(name), dict) or name not in row:
        row[name] = {"value": value, "evidence": [], "uncertainty": None}
    else:
        row[name] = value
    row.setdefault("field_results", {})[name] = {
        "value": value, "has_value": True, "needs_confirmation": False, "issues": [],
        "source": MODEL_SOURCE, "input_fields": [], "rule": None, "evidence": [], "detail": basis,
        "statement": {"status": MODEL_SOURCE, "reason_code": "model_fill", "value": value,
                      "candidates": [], "evidence": []},
    }


def adjustment_lines(values: Mapping[str, tuple[Any, str]], labels: Mapping[str, str]) -> tuple[str, ...]:
    """「字段名：值（依据：…）」逐字段一行。"""
    lines = []
    for name, (value, basis) in values.items():
        if isinstance(value, (list, dict)):
            shown = json.dumps(value, ensure_ascii=False)
        else:
            shown = str(value)
        lines.append(f"{labels.get(name, name)}：{shown}（依据：{basis}）")
    return tuple(lines)


# ---------------------------------------------------------------- 模型实现

PROMPT_FILE = "fill-prompt.md"
# fill-prompt.md 以这一行分成两部分：前一部分是字段补全的系统提示，后一部分是节目包适用范围与充值档的系统提示。
EXPAND_MARKER = "<!-- 节目包适用范围与充值档 -->"
_DEFAULT_PROMPT = Path(__file__).resolve().parents[3] / "rules" / PROMPT_FILE


def split_prompt(text: str) -> tuple[str, str]:
    """返回 (补全提示, 展开提示)；没有分隔行时展开提示为空。"""
    head, sep, tail = (text or "").partition(EXPAND_MARKER)
    return (head.rstrip() + "\n", tail.strip() + "\n") if sep else (text, "")


def load_prompt(rules_dir: Path, private: Path | None = None) -> str:
    """私有提示存在时优先，否则用仓库内的通用提示。"""
    if private is not None:
        try:
            return private.read_text(encoding="utf-8")
        except OSError:
            pass
    return (rules_dir / PROMPT_FILE).read_text(encoding="utf-8")


def parse_reply(text: str, missing: tuple[str, ...]) -> Filled | Failed:
    """回复须是一个 JSON 对象 {"fields": {字段: {"value": …, "basis": "…"}}}；取不出即 Failed。"""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):] if "{" in text else text
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return Failed("模型补全回复不是 JSON")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return Failed("模型补全回复不是 JSON")
    fields = data.get("fields") if isinstance(data, dict) else None
    if not isinstance(fields, dict):
        return Failed("模型补全回复缺少 fields")
    values = {}
    for name in missing:
        entry = fields.get(name)
        if isinstance(entry, dict) and "value" in entry:
            values[name] = (entry.get("value"), entry.get("basis"))
    return Filled(values)


class ModelFiller:
    """FillPort：一次调用补一条。call(system, user) -> 回复文本；异常一律 Unknown（交人工）。"""

    def __init__(self, call: Callable[[str, str], str], system: str) -> None:
        self.call = call
        self.system, self.expand_system = split_prompt(system)
        if not self.expand_system.strip():
            # 私有补全提示没有第二部分时，展开提示用仓库内的通用提示。
            try:
                self.expand_system = split_prompt(_DEFAULT_PROMPT.read_text(encoding="utf-8"))[1]
            except OSError:
                self.expand_system = ""

    def fill(self, request: FillRequest):
        user = json.dumps({
            "application": request.text,
            "fields": dict(request.fields),
            "missing": list(request.missing),
            "candidates": dict(request.candidates or {}),
            "company_history": dict(request.history or {}),
            "checklist_defaults": dict(request.defaults or {}),
        }, ensure_ascii=False, default=str)
        try:
            reply = self.call(self.system, user)
        except Exception as error:
            _LOG.warning("approval_fill_failed error=%s", type(error).__name__)
            return Unknown("模型补全调用失败")
        return parse_reply(reply, request.missing)

    def expand(self, payload: Mapping[str, Any]) -> dict | None:
        """整封一次：节目包适用范围、展开后的节目包行与充值档。取不出 JSON 或调用失败返回 None（由 guard 按没有说明处理）。"""
        if not self.expand_system.strip():
            return None
        try:
            reply = self.call(self.expand_system, json.dumps(dict(payload), ensure_ascii=False, default=str))
        except Exception as error:
            _LOG.warning("approval_expand_failed error=%s", type(error).__name__)
            return None
        return parse_expand_reply(reply)


def parse_expand_reply(text: str) -> dict | None:
    """回复须是一个 JSON 对象，含 policies 对象；否则 None。"""
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("policies"), dict):
        return None
    return data


# ---------------------------------------------------------------- 0.9.0 节目包展开与多档（主路与演练同口径）

EXPAND_FIELDS = ("policy_name", "benefit_type", "user_tags", "packages", "recharge_days", "gift_days",
                 "repeat_bonus", "effective_multiplier")


def _current_names(value: Any) -> list[str]:
    from .guard import _rows

    return [current for current, _ in _rows(value) or ()]


def expansion_payload(text: str, targets, parsed, history: Mapping[int, Any]) -> dict[str, Any]:
    """模型输入：原文（已遮盖地址）、本来会建的条目、本封点名包并集、各条同公司同类型最近一条政策的节目包。"""
    from .guard import named_packages

    policies = []
    for item in targets:
        values = {name: (item.values or {}).get(name) for name in EXPAND_FIELDS}
        values["packages"] = _current_names(values["packages"])
        policies.append({"key": str(item.draft_index), **values})
    return {
        "application": text,
        "policies": policies,
        "named_packages": [row[0] for row in named_packages(parsed).values()],
        "company_history_packages": {str(index): _current_names(rows) for index, rows in history.items()},
    }


def run_expansion(engine: Any, text: str, parsed: Any, plan: Any, today: Any):
    """补全之后、guard 之前调用。返回 (parsed, plan, Expansion | None)。

    只在原文触发范围用语或多个时长、且有本来会建的条目时调用模型（整封一次）；测试 / 正式档计入每日解析上限，
    达上限即不调（这些条目由 guard 按没有说明不建）。校验通过且需改值的条目写回草稿后整封重新 plan，
    重新 plan 前已有的「自动调整」按条目保留；重新 plan 失败时这些条目由 guard 按「重新核对未完成」不建。"""
    from .guard import evaluate, multi_tier, other_packages_apply
    from .ports import Mode

    if plan is None or getattr(parsed, "failure", None):
        return parsed, plan, None
    targets = [item for item in plan.items if (item.buildable or item.buildable_test) and item.draft_index is not None]
    if not targets or not (other_packages_apply(text) or multi_tier(text)):
        return parsed, plan, None
    expand = getattr(engine.filler, "expand", None)
    if expand is None:
        return parsed, plan, None
    if engine.mode is not Mode.DRYRUN:
        day = engine.now().date().isoformat()
        if engine.ledger.parses_on(day) >= engine.settings.daily_parse_limit:
            return parsed, plan, None
        engine.ledger.count_parse(engine.now())
    history = _history_packages(engine, targets, parsed, today)
    try:
        reply = expand(expansion_payload(text, targets, parsed, history))
    except Exception:
        reply = None
    engine.tally("expand_calls")
    expansion = evaluate(reply, plan, parsed, text, history)
    changes = {index: dict(check.changes) for index, check in expansion.items.items() if check.changes}
    if not changes:
        return parsed, plan, expansion
    refill = getattr(engine.parser, "refill", None)
    replanned = None
    if refill is not None:
        try:
            refilled = refill(parsed, changes, today)
            replanned = engine.plan(refilled, today)
        except Exception:
            _LOG.warning("approval_expand_refill_failed count=1")
            replanned = None
    if replanned is None:
        # 写回失败：改值的条目保持旧值，guard 比对期望值不符即不建。
        return parsed, plan, expansion
    before = {item.draft_index: item for item in plan.items}
    items = []
    for item in replanned.items:
        old = before.get(item.draft_index)
        if old is not None and not old.buildable and not item.buildable:
            item = old   # 本来就不建的条目保留原因（含补全失败的说明）
        elif old is not None:
            item = replace(item, adjustments=tuple(dict.fromkeys((*old.adjustments, *item.adjustments))))
        items.append(item)
    return refilled, replace(replanned, items=tuple(items)), expansion


def _history_packages(engine: Any, targets, parsed, today: Any) -> dict[int, Any]:
    """只读现查同公司同类型最近一条「配置完成」政策的节目包行（明道云端口的 history_packages(item, country, today)，
    没有则空）。today 为本次判定日：只取判定日之前创建的历史政策（演练档为同意回复日，正式档为当天）。
    缓存键为本条草稿查实的公司（草稿「公司」值，不是整封的国家）+ 政策类型 + 优惠类型 + 判定日（修复轮 F7）；
    草稿公司取不到时不缓存、逐条查。读取出错按查不到处理（E1 展开即不建）。"""
    from .guard import _draft_value
    lookup = getattr(engine.mingdao, "history_packages", None)
    if lookup is None:
        return {}
    cache: dict[tuple, Any] = {}
    out: dict[int, Any] = {}
    for item in targets:
        company = _draft_value(parsed, item.draft_index, "company")
        key = (company, item.policy_type, item.benefit_type, today) if isinstance(company, str) and company else None
        if key is None or key not in cache:
            try:
                found = lookup(item, getattr(parsed, "country", None), today)
            except Exception:
                _LOG.warning("approval_history_packages_failed count=1")
                found = None
            if key is None:
                out[item.draft_index] = found
                continue
            cache[key] = found
        out[item.draft_index] = cache[key]
    return out


def anthropic_call(config: Mapping[str, str]) -> Callable[[str, str], str]:
    """沿用解析的主用 Anthropic 配置（密钥、端点、模型）；不读进程环境覆盖。"""
    from ..ai.anthropic import trial_client
    from ..parse.model import DEFAULT_MODEL

    api_key = config.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("缺少 ANTHROPIC_API_KEY")
    base_url = config.get("ANTHROPIC_BASE_URL")
    model = config.get("ANTHROPIC_MODEL", DEFAULT_MODEL)

    def call(system: str, user: str) -> str:
        with trial_client(api_key=api_key, base_url=base_url) as client:
            reply = client.messages.create(model=model, max_tokens=4096, system=system,
                                           messages=[{"role": "user", "content": user}])
        return "".join(getattr(block, "text", "") for block in getattr(reply, "content", ())
                       if getattr(block, "type", None) == "text")

    return call
