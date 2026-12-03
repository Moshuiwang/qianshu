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
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..mail.message import request_text
from .redact import redact_quoted_headers
from .judge import judge_reply
from .ports import (
    NEEDS_APPLICANT, NEEDS_CONFIGURER, OTHER_REASON, Comparison, DrillSummary, Failed, MailReader, NotFound,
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


def run(engine: Engine, reader: MailReader, validity: dict[str, int]) -> None:
    ledger = engine.ledger
    if ledger.has_notice(SUMMARY_NOTICE):
        return
    settings = engine.settings
    now = engine.now()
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

    # 第一段：逐封判定（只读正文，不解析），结果先落台账。
    for row in rows:
        if ledger.replay_reply(row.message_id) is not None:
            continue
        if row.sender != engine.owner:
            ledger.mark_replay_reply(row.message_id, "not_owner", None, row.sent_at, engine.now())
            continue
        verdict = judge_reply(reader.body_parts("sent", validity["sent"], row.uid))
        if not verdict.approved:
            outcome, app_id = "not_approved", None
        else:
            app_row = ledger.find("inbox", row.in_reply_to) if row.in_reply_to else None
            if app_row is None or not app_row.message_id:
                outcome, app_id = "unmatched", None
            else:
                outcome, app_id = "approved", app_row.message_id
        ledger.mark_replay_reply(row.message_id, outcome, app_id, row.sent_at, engine.now())

    # 第二段：按申请去重后逐封解析、plan、对照，受回放上限约束。
    pending: dict[str, Any] = {}
    for item in ledger.replay_replies():
        if item["outcome"] == "approved" and item["application_id"] not in pending:
            if ledger.replay_app(item["application_id"]) is None:
                pending[item["application_id"]] = item
    limit_reached = False
    for app_id, reply in sorted(pending.items(), key=lambda pair: pair[1]["sent_at"] or ""):
        if ledger.replay_parsed() >= settings.replay_limit:
            limit_reached = True
            break
        app_row = ledger.find("inbox", app_id)
        if app_row is None:
            continue  # 索引正在重建，下轮再跑。
        text = redact_quoted_headers(request_text(reader.body_parts("inbox", validity["inbox"], app_row.uid)))
        ledger.claim_replay(app_id, reply["reply_id"], engine.now())
        _replay_one(engine, app_id, reply, text)
    remaining = sum(1 for app_id in pending if ledger.replay_app(app_id) is None)
    if remaining and ledger.replay_parsed() >= settings.replay_limit:
        limit_reached = True

    stats = summarize(engine, limit_reached, remaining)
    directory = settings.drill_dir
    if directory is not None:
        _write(directory / "summary.json", json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    if remaining == 0 or limit_reached:
        if ledger.notice_once(SUMMARY_NOTICE, engine.now()):
            engine.report(DrillSummary(stats))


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
                                 int(bool(entry["name_check"] and entry["name_check"]["match"]))))
    status = "done" if record["status"] == "parsed" else record["status"]
    engine.ledger.finish_replay(app_id, status, record["country"], record["failure"], rows)
    directory = engine.settings.drill_dir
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
        "missing": list(item.missing),
        "tags": [{"name": tag.name,
                  "created_at": tag.created_at.isoformat() if tag.created_at else None,
                  "status": _tag_status(tag.created_at, approved_at)} for tag in item.tags],
        "values": dict(item.values),
        "comparison": None,
        "name_check": None,
    }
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


def _bucket() -> dict[str, Any]:
    return {"items": 0, "buildable": 0, "blocked": 0, "rate": None, "compared": 0,
            "compared_with_diff": 0, "reasons": defaultdict(int),
            "names_compared": 0, "names_matched": 0, "name_match_rate": None,
            "categories": {NEEDS_APPLICANT: 0, NEEDS_CONFIGURER: 0, OTHER_REASON: 0},
            "tags_total": 0, "tags_available": 0, "tags_unknown": 0, "tag_rate": None}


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
    for table in (by_country, by_combo, by_company):
        for bucket in table.values():
            bucket["rate"] = round(bucket["buildable"] / bucket["items"], 4) if bucket["items"] else None
            judged = bucket["tags_total"] - bucket["tags_unknown"]
            bucket["tag_rate"] = round(bucket["tags_available"] / judged, 4) if judged else None
            names = bucket["names_compared"]
            bucket["name_match_rate"] = round(bucket["names_matched"] / names, 4) if names else None
            bucket["reasons"] = dict(bucket["reasons"])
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
            "not_approved": replies["not_approved"],
            "not_owner": replies["not_owner"],
            "missing_target": replies["missing_target"],
        },
        "applications": {
            "parsed": sum(1 for row in apps if row["status"] == "done"),
            "failed": dict(failed),
            "interrupted": interrupted,
        },
        "limit_reached": limit_reached,
        "remaining": remaining,
        "by_country": {key: dict(value) for key, value in sorted(by_country.items())},
        "by_combo": {key: dict(value) for key, value in sorted(by_combo.items())},
        "by_company": {key: dict(value) for key, value in sorted(by_company.items())},
    }
    if limit_reached:
        stats["note"] = f"已达回放上限，余 {remaining} 封未跑"
    return stats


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
