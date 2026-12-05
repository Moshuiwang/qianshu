"""演练档：批量回放「已发送」里的历史同意回复（G602），写入调用为 0。

- 驱动：登记了 QIANSHU_APPROVAL_TARGETS 时只跑登记的几封；否则回放近 replay_days 天
  产品负责人发出的全部回复，按关键词判同意、按 In-Reply-To 对上收件箱原申请。
- 每封申请产出 <指纹>.json 与 <指纹>.md，另写 summary.json（字段见 README.md）；不发群，
  群里只在回放结束（跑完或达上限）时发一条「演练汇总」。
- 回放解析不计入每日解析上限，另受一次性回放上限约束。
- 可中断、可续跑：回复判定与申请占用都先落台账，重启后跳过。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..mail.message import request_text
from .redact import redact
from ..mail.imap import MailError, MailUnavailable
from .judge import contains_original, judge_reply
from .ports import (
    CATEGORIES, Comparison, DrillSummary, Failed, MailReader, NotFound,
    PlanItem, name_key, reason_category,
)

if TYPE_CHECKING:
    from .flow import Engine

SCHEMA = "qianshu.drill.v1"
SUMMARY_SCHEMA = "qianshu.drill-summary.v1"
SUMMARY_NOTICE = "drill-summary"
UNKNOWN_COUNTRY = "国家不明"
UNKNOWN_COMPANY = "公司不明"


def fingerprint(message_id: str) -> str:
    return hashlib.sha256(message_id.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DrillOptions:
    """080 一次性只读演练（drill_once）对演练档的附加约束；常驻演练档不挂（engine 上没有 drill_options）。

    - until：水位，只取发送时刻 ≤ until 的回复（发送时刻未知的不取）；
    - newest：样本上限，按同意回复发送时刻取最近的若干封申请；
    - first：只跑样本里的前 N 封（试通用，样本按发送时刻从新到旧）；
    - halt()：每封开跑前调用，返回非空文字即停（费用上限），汇总写「停止于第 k 封」；
    - start(app_id) / enrich(record, reply)：逐封开跑前与逐封 json 写出前的钩子（用量、写入计数、群汇报预览）。
    """

    until: datetime | None = None
    newest: int | None = None
    first: int | None = None
    halt: Callable[[], str | None] | None = None
    start: Callable[[str], None] | None = None
    enrich: Callable[[dict, Mapping[str, Any]], None] | None = None


def _options(engine: Any) -> DrillOptions | None:
    options = getattr(engine, "drill_options", None)
    return options if isinstance(options, DrillOptions) else None


def run(engine: Engine, reader: MailReader, validity: dict[str, int]) -> None:
    ledger = engine.ledger
    if ledger.has_notice(SUMMARY_NOTICE):
        return
    settings = engine.settings
    now = engine.now()
    options = _options(engine)
    if settings.targets:
        rows = []
        for target in settings.targets:
            row = ledger.find("sent", target)
            if row is None:
                if ledger.replay_reply(target) is None:
                    ledger.mark_replay_reply(target, "missing_target", None, None, now)
            else:
                rows.append(row)
    else:
        cutoff = now - timedelta(days=settings.replay_days)
        rows = [row for row in ledger.headers("sent")
                if row.sender == engine.owner and row.message_id
                and row.sent_at is not None and row.sent_at >= cutoff]
    if options is not None and options.until is not None:
        # 080：只取水位之前（含）发出的回复；发送时刻未知的不取。
        rows = [row for row in rows if row.sent_at is not None and row.sent_at <= options.until]

    # 第一段：逐封判定（只读正文，不解析），结果先落台账。
    for row in rows:
        if ledger.replay_reply(row.message_id) is not None:
            continue
        if row.sender != engine.owner:
            ledger.mark_replay_reply(row.message_id, "not_owner", None, row.sent_at, engine.now())
            continue
        authored: tuple[str, ...] = ()
        try:
            verdict = judge_reply(reader.body_parts("sent", validity["sent"], row.uid))
        except MailUnavailable:
            raise
        except MailError:
            ledger.mark_replay_reply(row.message_id, "unreadable", None, row.sent_at, engine.now())
            continue
        if not verdict.approved:
            # S-1-4 第 9 项：未判同意再细分「切不准」与「提到同意但白名单未命中」，汇总里另列计数。
            outcome, app_id = _not_approved_outcome(verdict), None
        else:
            engine.tally("approved")
            authored = verdict.authored_parts
            app_row = ledger.find("inbox", row.in_reply_to) if row.in_reply_to else None
            if app_row is None or not app_row.message_id:
                outcome, app_id = "unmatched", None
            elif ledger.count("inbox", app_row.message_id) > 1:
                outcome, app_id = "not_unique", app_row.message_id
            else:
                outcome, app_id = "approved", app_row.message_id
        ledger.mark_replay_reply(row.message_id, outcome, app_id, row.sent_at, engine.now(), authored)

    # 第二段：按申请去重后逐封解析、plan、对照，受回放上限约束。
    pending: dict[str, Any] = {}
    for item in ledger.replay_replies():
        if item["outcome"] == "approved" and item["application_id"] not in pending:
            if ledger.replay_app(item["application_id"]) is None:
                pending[item["application_id"]] = item
    limit_reached = False
    halted: dict[str, Any] | None = None
    order = sorted(pending.items(), key=lambda pair: pair[1]["sent_at"] or "")
    if options is not None:
        order, done = _sample(ledger, options)
    for app_id, reply in order:
        if ledger.replay_parsed() >= settings.replay_limit:
            limit_reached = True
            break
        if options is not None:
            if options.first is not None and done >= options.first:
                limit_reached = True
                break
            reason = options.halt() if options.halt is not None else None
            if reason:
                halted = {"reason": reason, "after": done}
                limit_reached = True
                break
            if options.start is not None:
                options.start(app_id)
            done += 1
        app_row = ledger.find("inbox", app_id)
        if app_row is None:
            if options is not None:
                done -= 1
            continue  # 索引正在重建，下轮再跑。
        try:
            attachments = reader.attachments("inbox", validity["inbox"], app_row.uid)
            raw = "" if attachments else request_text(reader.body_parts("inbox", validity["inbox"], app_row.uid))
        except MailUnavailable:
            raise
        except MailError:
            ledger.claim_replay(app_id, reply["reply_id"], engine.now())
            ledger.finish_replay(app_id, "unreadable", None, "邮件读不出，交人工", [])
            engine.tally("not_built")
            _early_record(engine, app_id, reply, "unreadable", "邮件读不出，交人工")
            continue
        ledger.claim_replay(app_id, reply["reply_id"], engine.now())
        if attachments:
            ledger.finish_replay(app_id, "attachments", None, "申请含附件 / 图片未解析，交人工", [])
            engine.tally("not_built")
            _early_record(engine, app_id, reply, "attachments", "申请含附件 / 图片未解析，交人工")
            continue
        if contains_original(tuple(json.loads(reply["authored_json"] or "[]")), raw):
            ledger.finish_replay(app_id, "no_separation", None, "新写部分与原文之间没有分隔", [])
            engine.tally("not_built")
            _early_record(engine, app_id, reply, "no_separation", "新写部分与原文之间没有分隔")
            continue
        _replay_one(engine, app_id, reply, redact(raw))
    if options is not None:
        remaining = sum(1 for app_id, _ in order if ledger.replay_app(app_id) is None)
    else:
        remaining = sum(1 for app_id in pending if ledger.replay_app(app_id) is None)
    if remaining and ledger.replay_parsed() >= settings.replay_limit:
        limit_reached = True

    stats = summarize(engine, limit_reached, remaining)
    if options is not None:
        stats["sample"] = {"until": options.until.isoformat() if options.until else None,
                           "newest": options.newest, "first": options.first, "size": len(order)}
        if halted is not None:
            stats["halted"] = halted
            stats["note"] = f"{halted['reason']}，停止于第 {halted['after']} 封（已跑完 {halted['after']} 封），余 {remaining} 封未跑"
    directory = settings.drill_dir
    if directory is not None:
        _write(directory / "summary.json", json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    if remaining == 0 or limit_reached:
        if ledger.notice_once(SUMMARY_NOTICE, engine.now()):
            engine.report(DrillSummary(stats))


def _sample(ledger: Any, options: DrillOptions) -> tuple[list, int]:
    """080：样本 = 判同意且对上申请的回复（每封申请取最早一封回复），按回复发送时刻从新到旧取最近 newest 封。
    续跑时样本不变（含已跑过的）；返回（样本中尚未占用的申请，样本中已跑完的封数）。"""
    first_reply: dict[str, Any] = {}
    for item in ledger.replay_replies():
        if item["outcome"] != "approved" or not item["application_id"]:
            continue
        if options.until is not None and not _not_after(item["sent_at"], options.until):
            continue  # 副本里早先（不带水位）判过的回复也按水位剔除
        known = first_reply.get(item["application_id"])
        if known is None or (item["sent_at"] or "") < (known["sent_at"] or ""):
            first_reply[item["application_id"]] = item
    newest_first = sorted(first_reply.items(), key=lambda pair: pair[1]["sent_at"] or "", reverse=True)
    if options.newest is not None:
        newest_first = newest_first[:options.newest]
    todo, done = [], 0
    for app_id, reply in newest_first:
        row = ledger.replay_app(app_id)
        if row is None:
            todo.append((app_id, reply))
        elif row["status"] != "claimed":
            done += 1
    return todo, done


def _not_after(sent_at: str | None, until: datetime) -> bool:
    try:
        return sent_at is not None and datetime.fromisoformat(sent_at) <= until
    except ValueError:
        return False


def _early_record(engine: Any, app_id: str, reply: Mapping[str, Any], status: str, failure: str) -> None:
    """080：未进解析就交人工的申请也写一份逐封 json（只在 drill_once 挂了 DrillOptions 时写）。"""
    options = _options(engine)
    directory = engine.settings.drill_dir
    if options is None or directory is None:
        return
    record: dict[str, Any] = {
        "schema": SCHEMA, "application_fp": fingerprint(app_id), "reply_fp": fingerprint(reply["reply_id"]),
        "reply_sent_at": reply["sent_at"], "today": None, "country": None, "status": status,
        "failure": failure, "items": [],
    }
    if options.enrich is not None:
        options.enrich(record, reply)
    _write(directory / f"{record['application_fp'][:16]}.json",
           json.dumps(record, ensure_ascii=False, indent=2, default=str))


CUT_UNCERTAIN = "not_approved:cut"
NOT_WHITELISTED = "not_approved:whitelist"


def _not_approved_outcome(verdict: Any) -> str:
    if "切不准" in (verdict.reason or ""):
        return CUT_UNCERTAIN
    return NOT_WHITELISTED if verdict.mentions_agree else "not_approved"


def _replay_one(engine: Engine, app_id: str, reply: Mapping[str, Any], text: str) -> None:
    record: dict[str, Any] = {
        "schema": SCHEMA,
        "application_fp": fingerprint(app_id),
        "reply_fp": fingerprint(reply["reply_id"]),
        "reply_sent_at": reply["sent_at"],
        "today": None,
        "country": None,
        "status": "parsed",
        "failure": None,
        "items": [],
    }
    rows: list[tuple] = []
    approved_at = datetime.fromisoformat(reply["sent_at"]) if reply["sent_at"] else None
    if not text.strip():
        record.update(status="no_body", failure="申请邮件没有可读正文")
    elif approved_at is None:
        record.update(status="no_reply_time", failure="同意回复的发送时刻未知，无法确定判定基准日")
    else:
        # 演练档的「今天」取同意回复发送时刻（UTC 日期），R1～R8 全部以它为基准（G622）。
        today = approved_at.astimezone(timezone.utc).date()
        record["today"] = today.isoformat()
        parsed = engine.parse(text, today)
        record["country"] = parsed.country
        if parsed.failure or not parsed.drafts:
            record.update(status="parse_failed", failure=parsed.failure or "没有解析出政策")
        else:
            plan = engine.plan(parsed, today)
            # 0.6.4：演练档同样走模型补全，看放宽后的可建数（演练写入仍为 0）。
            parsed, plan = engine.fill(text, parsed, plan, today)
            from .fill import run_expansion
            from .flow import with_hints
            from .guard import guard_plan
            # 0.9.0（#270 S-1-1）：节目包适用范围与充值档由模型说明、guard 硬校验；补全天数不一致照旧不建（与主路同口径）。
            parsed, plan, expansion = run_expansion(engine, text, parsed, plan, today)
            plan = guard_plan(with_hints(plan, parsed), parsed, text, expansion)
            if plan is None:
                record.update(status="plan_failed", failure="建单前置核对异常")
            else:
                record["country"] = plan.country or parsed.country
                for item in plan.items:
                    entry, compared = _item(engine, item, approved_at)
                    record["items"].append(entry)
                    statuses = [tag["status"] for tag in entry["tags"]]
                    rows.append((item.key, item.country or record["country"], item.policy_type,
                                 item.benefit_type, int(item.buildable), int(item.duplicate),
                                 item.reason_code, item.reason, compared, item.company, entry["category"] or "",
                                 len(statuses), statuses.count("available"), statuses.count("unknown"),
                                 int(entry["name_check"] is not None),
                                 int(bool(entry["name_check"] and entry["name_check"]["match"])),
                                 entry["same_tag"]["verdict"] if entry["same_tag"] else "",
                                 json.dumps(entry["parse_reasons"], ensure_ascii=False),
                                 entry["mingdao"]["status"], entry["mingdao"]["reason"], entry["reason_side"],
                                 int(entry["buildable_test"])))
    status = "done" if record["status"] == "parsed" else record["status"]
    # 本轮不建数：整封未能出条目计 1，出了条目的按判不建的条目数计。
    engine.tally("not_built", 1 if status != "done" else sum(1 for item in record["items"] if not item["buildable"]))
    engine.ledger.finish_replay(app_id, status, record["country"], record["failure"], rows)
    directory = engine.settings.drill_dir
    options = _options(engine)
    if options is not None and options.enrich is not None:
        options.enrich(record, reply)
    if directory is not None:
        stem = record["application_fp"][:16]
        _write(directory / f"{stem}.json", json.dumps(record, ensure_ascii=False, indent=2, default=str))
        render = engine.markdown or default_markdown
        try:
            markdown = render(record)
        except Exception:
            markdown = default_markdown(record)
        _write(directory / f"{stem}.md", markdown)


def _tag_status(created_at: datetime | None, approved_at: datetime | None) -> str:
    """G620：标签行创建时间早于同意回复时间 → 同意时刻可查到；否则当时缺标签。"""
    if approved_at is None:
        return "unknown"
    return "available" if created_at is not None and created_at < approved_at else "missing"


def _item(engine: Engine, item: PlanItem, approved_at: datetime | None = None) -> tuple[dict[str, Any], str]:
    entry: dict[str, Any] = {
        "key": item.key,
        "name": item.name,
        "country": item.country,
        "company": item.company,
        "policy_type": item.policy_type,
        "benefit_type": item.benefit_type,
        "buildable": item.buildable,
        "duplicate": item.duplicate,
        "reason_code": item.reason_code,
        "reason": item.reason,
        "category": None if item.buildable else reason_category(item.reason_code, item.reason),
        # 0.6.3 F2：分层原因（只有原因码与字段名）。
        "parse_reasons": [{"field": field, "code": code} for field, code in item.parse_reasons],
        "mingdao": {"status": item.mingdao_status, "reason": item.mingdao_reason},
        "reason_side": item.reason_side,
        # 0.6.3 F3：测试档口径可建（不查已验证组合清单，其余门禁照查）。
        "buildable_test": bool(item.buildable or item.buildable_test),
        "missing": list(item.missing),
        "tags": [{"name": tag.name,
                  "created_at": tag.created_at.isoformat() if tag.created_at else None,
                  "status": _tag_status(tag.created_at, approved_at)} for tag in item.tags],
        "values": dict(item.values),
        "adjustments": list(item.adjustments),
        "comparison": None,
        "name_check": None,
    }
    entry["same_tag"] = _same_tag(item, None)
    compared = "none"
    # G624：每条都尝试对照（同名命中或其他方式可对照到的记录）。
    try:
        result = engine.mingdao.compare_existing(item)
    except Exception:
        result = Failed("对照调用异常")
    if isinstance(result, Comparison):
        fields = [{"field": f.field, "status": f.status, "planned": f.planned, "existing": f.existing}
                  for f in result.fields]
        entry["comparison"] = {"status": "compared", "record_id": result.record_id, "fields": fields}
        compared = "same" if all(f.status == "same" for f in result.fields) else "diff"
        if entry["same_tag"] is not None and entry["same_tag"]["verdict"] == "unknown":
            entry["same_tag"] = _same_tag(item, result)
        if result.existing_name is not None:
            entry["name_check"] = {"robot": item.name, "configurator": result.existing_name,
                                   "match": name_key(item.name) == name_key(result.existing_name)}
    elif isinstance(result, NotFound):
        if item.duplicate:
            entry["comparison"] = {"status": "not_found", "record_id": None, "fields": []}
            compared = "not_found"
    else:
        status = "failed" if isinstance(result, Failed) else "unknown"
        entry["comparison"] = {"status": status, "record_id": None, "fields": [],
                               "reason": getattr(result, "reason", "")}
        compared = status
    return entry, compared


SAME_TAG_PREFIX = "平台已有同标签政策"


def _day(value: Any):
    try:
        return datetime.fromisoformat(str(value)[:10]).date() if value else None
    except ValueError:
        return None


def _same_tag(item: PlanItem, comparison: Comparison | None) -> dict[str, Any] | None:
    """G626：统计「正式档会被同标签门禁拦下」的条目，并判它是否其实是续期（与现有同标签政策起止日期都不重叠）。

    命中条件：PlanItem.existing_same_tag 非空（演练档 plan 不拦，在可建条目上带回），或不建原因以
    「平台已有同标签政策」开头。现有记录日期取 existing_same_tag；没有时取 compare_existing 的
    start_date / end_date 现值；任一侧日期拿不到即「无法判定」。
    """
    flagged = any((text or "").startswith(SAME_TAG_PREFIX) for text in (item.reason_code, item.reason))
    records = [tuple(record) for record in item.existing_same_tag]
    if not records and not flagged:
        return None
    found = {f.field: f.existing for f in comparison.fields} if comparison is not None else {}
    compared_dates = (found.get("start_date"), found.get("end_date"))
    periods = []
    for record in records:
        start_end = (record[1], record[2]) if len(record) >= 3 else (None, None)
        if (start_end[0] is None or start_end[1] is None) and comparison is not None \
                and record and record[0] == comparison.record_id:
            # 条目上日期为空时，回退用对照端口返回的同一记录的日期（审核 #10）。
            start_end = compared_dates
        periods.append(start_end)
    if not periods and comparison is not None and ("start_date" in found or "end_date" in found):
        periods = [compared_dates]
    start, end = _day(item.values.get("start_date")), _day(item.values.get("end_date"))
    spans = [(_day(a), _day(b)) for a, b in periods]
    if start is None or end is None or not spans or any(a is None or b is None for a, b in spans):
        verdict = "unknown"
    elif all(b < start or a > end for a, b in spans):
        verdict = "renewal"
    else:
        verdict = "overlap"
    return {"verdict": verdict, "records": [list(record) for record in records],
            "periods": [[a, b] for a, b in periods]}


def _bucket() -> dict[str, Any]:
    return {"items": 0, "buildable": 0, "buildable_test": 0, "blocked": 0, "rate": None, "compared": 0,
            "compared_with_diff": 0, "reasons": defaultdict(int),
            "names_compared": 0, "names_matched": 0, "name_match_rate": None,
            "categories": {category: 0 for category in CATEGORIES},
            "tags_total": 0, "tags_available": 0, "tags_unknown": 0, "tag_rate": None,
            "parse_reasons": defaultdict(int), "mingdao_reasons": defaultdict(int), "reason_sides": defaultdict(int)}


def _layers(bucket: dict[str, Any], row: Any) -> None:
    """0.6.3 F2 / F3：分层原因计数与测试档口径可建数。只计原因码、字段名与次数。"""
    if row["buildable_test"] or row["buildable"]:
        bucket["buildable_test"] += 1
    for reason in json.loads(row["parse_reasons"] or "[]"):
        bucket["parse_reasons"][f"{reason['field']}:{reason['code']}"] += 1
    if row["mingdao_status"] == "blocked":
        bucket["mingdao_reasons"][row["mingdao_reason"] or "未注明"] += 1
    elif row["mingdao_status"] == "not_run":
        bucket["mingdao_reasons"][MINGDAO_NOT_RUN_LABEL] += 1
    if not row["buildable"] and row["reason_side"]:
        bucket["reason_sides"][row["reason_side"]] += 1


MINGDAO_NOT_RUN_LABEL = "明道云侧未运行"


def summarize(engine: Engine, limit_reached: bool, remaining: int) -> dict[str, Any]:
    ledger = engine.ledger
    settings = engine.settings
    replies = defaultdict(int)
    for row in ledger.replay_replies():
        replies[row["outcome"]] += 1
    apps = ledger.replay_apps()
    failed = defaultdict(int)
    for row in apps:
        if row["status"] not in ("done", "claimed"):
            failed[row["status"]] += 1
    interrupted = sum(1 for row in apps if row["status"] == "claimed")
    by_country: dict[str, dict] = defaultdict(_bucket)
    by_combo: dict[str, dict] = defaultdict(_bucket)
    by_company: dict[str, dict] = defaultdict(_bucket)
    for row in ledger.replay_items():
        combo = f"{row['policy_type'] or '未定'} × {row['benefit_type'] or '未定'}"
        for bucket in (by_country[row["country"] or UNKNOWN_COUNTRY], by_combo[combo],
                       by_company[row["company"] or UNKNOWN_COMPANY]):
            bucket["items"] += 1
            bucket["tags_total"] += row["tags_total"]
            bucket["tags_available"] += row["tags_available"]
            bucket["tags_unknown"] += row["tags_unknown"]
            if row["buildable"]:
                bucket["buildable"] += 1
            else:
                bucket["blocked"] += 1
                bucket["reasons"][row["reason_code"] or row["reason"] or "未注明"] += 1
                bucket["categories"][row["category"]] += 1
            if row["compared"] != "none":
                bucket["compared"] += 1
                if row["compared"] != "same":
                    bucket["compared_with_diff"] += 1
            bucket["names_compared"] += row["name_checked"]
            bucket["names_matched"] += row["name_match"]
            _layers(bucket, row)
    for table in (by_country, by_combo, by_company):
        for bucket in table.values():
            bucket["rate"] = round(bucket["buildable"] / bucket["items"], 4) if bucket["items"] else None
            judged = bucket["tags_total"] - bucket["tags_unknown"]
            bucket["tag_rate"] = round(bucket["tags_available"] / judged, 4) if judged else None
            names = bucket["names_compared"]
            bucket["name_match_rate"] = round(bucket["names_matched"] / names, 4) if names else None
            for key in ("reasons", "parse_reasons", "mingdao_reasons", "reason_sides"):
                bucket[key] = dict(bucket[key])
    same_tag = defaultdict(int)
    for row in ledger.replay_items():
        if row["same_tag"]:
            same_tag["blocked"] += 1
            same_tag[row["same_tag"]] += 1
    copies = ledger.sent_copies()
    replayed = [row["reply_id"] for row in ledger.replay_replies() if row["outcome"] != "missing_target"]
    stats = {
        "schema": SUMMARY_SCHEMA,
        "generated_at": engine.now().isoformat(),
        "source": "targets" if settings.targets else "window",
        "window_days": None if settings.targets else settings.replay_days,
        "replay_limit": settings.replay_limit,
        "replies": {
            "logical": len(replayed),
            "extra_copies": sum(copies.get(reply_id, 1) - 1 for reply_id in replayed),
            "approved": replies["approved"],
            "unmatched": replies["unmatched"],
            # not_approved 为全部未判同意（含下面两项细分）；whitelist_missed：提到「同意」但白名单未命中；
            # cut_uncertain：新写部分切不准。
            "not_approved": replies["not_approved"] + replies[NOT_WHITELISTED] + replies[CUT_UNCERTAIN],
            "whitelist_missed": replies[NOT_WHITELISTED],
            "cut_uncertain": replies[CUT_UNCERTAIN],
            "not_owner": replies["not_owner"],
            "not_unique": replies["not_unique"],
            "unreadable": replies["unreadable"],
            "missing_target": replies["missing_target"],
        },
        "applications": {
            "parsed": sum(1 for row in apps if row["status"] == "done"),
            "failed": dict(failed),
            "interrupted": interrupted,
        },
        # S-1-4 第 9 项：全部条目的可建 / 不建合计（不建原因明细见 by_country 等的 reasons）。
        "totals": _totals(ledger),
        "same_tag": {"blocked": same_tag["blocked"], "renewal": same_tag["renewal"],
                     "overlap": same_tag["overlap"], "undetermined": same_tag["unknown"]},
        "limit_reached": limit_reached,
        "remaining": remaining,
        "by_country": {key: dict(value) for key, value in sorted(by_country.items())},
        "by_combo": {key: dict(value) for key, value in sorted(by_combo.items())},
        "by_company": {key: dict(value) for key, value in sorted(by_company.items())},
    }
    if settings.drill_preface:
        stats["preface"] = settings.drill_preface
    if limit_reached:
        stats["note"] = f"已达回放上限，余 {remaining} 封未跑"
    return stats


def _totals(ledger: Any) -> dict[str, Any]:
    items = buildable = blocked = 0
    reasons: dict[str, int] = defaultdict(int)
    # 080（070 记账第 4 项）：转人工原因统一按 reason_category 归类，与群汇报分组同口径。
    categories = {category: 0 for category in CATEGORIES}
    layers = {"buildable_test": 0, "parse_reasons": defaultdict(int), "mingdao_reasons": defaultdict(int),
              "reason_sides": defaultdict(int)}
    for row in ledger.replay_items():
        items += 1
        if row["buildable"]:
            buildable += 1
        else:
            blocked += 1
            reasons[row["reason_code"] or row["reason"] or "未注明"] += 1
            categories[row["category"] or reason_category(row["reason_code"], row["reason"])] += 1
        _layers(layers, row)
    return {"items": items, "buildable": buildable, "buildable_test": layers["buildable_test"], "blocked": blocked,
            "reasons": dict(reasons), "categories": categories, "parse_reasons": dict(layers["parse_reasons"]),
            "mingdao_reasons": dict(layers["mingdao_reasons"]), "reason_sides": dict(layers["reason_sides"])}


def default_markdown(record: Mapping[str, Any]) -> str:
    """占位格式化；正式版本由 S-1-3 的格式化函数替换（Engine(markdown=...)）。"""
    lines = [f"# 演练回放 {record['application_fp'][:16]}", "",
             f"- 回复时刻（UTC）：{record['reply_sent_at']}", f"- 国家：{record['country'] or '未知'}",
             f"- 状态：{record['status']}" + (f"（{record['failure']}）" if record.get("failure") else ""), ""]
    for item in record["items"]:
        verdict = "可建" if item["buildable"] else f"不建：{item['reason'] or item['reason_code']}"
        lines.append(f"## {item['name']}（{verdict}）")
        lines.append(f"- 政策类型 × 优惠类型：{item['policy_type']} × {item['benefit_type']}")
        if item["tags"]:
            marks = {"available": "同意时刻可查到", "missing": "当时缺标签", "unknown": "未知"}
            lines.append("- 标签：" + "；".join(f"{t['name']}（{marks[t['status']]}）" for t in item["tags"]))
        if item.get("same_tag"):
            marks = {"renewal": "续期（与现有同标签政策日期不重叠）", "overlap": "日期重叠", "unknown": "无法判定"}
            lines.append(f"- 同标签拦截：{marks[item['same_tag']['verdict']]}")
        if not item["buildable"]:
            parse = "、".join(f"{r['field']}（{r['code']}）" for r in item.get("parse_reasons") or []) or "无"
            mingdao = item.get("mingdao") or {}
            side = {"parse": "解析侧", "mingdao": "明道云侧"}.get(item.get("reason_side") or "", "未知")
            shown = (MINGDAO_NOT_RUN_LABEL if mingdao.get("status") == "not_run"
                     else mingdao.get("reason") or ("可建" if mingdao.get("status") == "buildable" else "未知"))
            lines.append(f"- 解析侧原因：{parse}；明道云侧：{shown}；采用：{side}")
        if item.get("buildable_test") and not item["buildable"]:
            lines.append("- 测试档口径可建（不查已验证组合清单）")
        if item["missing"]:
            lines.append(f"- 缺的前置：{'、'.join(item['missing'])}")
        if item["comparison"]:
            lines.append(f"- 对照：{item['comparison']['status']}")
        if item.get("name_check"):
            check = item["name_check"]
            lines.append(f"- 机器人名 / 配置人名 / 是否一致：{check['robot']} / {check['configurator']} / "
                         f"{'一致' if check['match'] else '不一致'}")
        lines.append("")
    return "\n".join(lines)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise
