"""060 主路：由「已发送」同意回复驱动的单线程建单（Trace #221 §0、附录 A1–A3）。

一轮 run_once：先收尾台账里未完成的申请 → 只读同步头部索引 → 按档位挑回复 → 关键词判同意 →
找所回复的收件箱申请 → 解析 → plan → 演练（写入 0）/ 测试（至多 1 张，回读一致后台账记「待人工删除」，
主路不调用删除，G699）/ 正式（存档后逐条串行建单）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..config import ApprovalSettings
from ..mail.imap import MailError, MailUnavailable
from ..mail.message import request_text
from . import drill
from .fill import run_expansion
from .guard import guard_plan
from .judge import contains_original, judge_reply
from .ledger import HeaderRow, Ledger
from .mailbox import sync_index
from .ports import (
    TEST_PREFIX, ArchiveBatch, FillRequest, ArchiveOutcome, ArchivePort, Built, Created, DailyParseLimit, Failed, Link,
    LoginDown, MailReader, Match, MingdaoPort, Mode, NotApproved, NotBuilt, NotFound, Parsed, ParserPort, Plan,
    PlanItem,
    Mismatch, ReadFailing, ReadRecovered, ReportPort, ResultUnknown, SenderParseFailing, StopWrite, TestDeleteResult,
    Unknown, name_key,
    reason_category,
)
from .redact import redact

_LOG = logging.getLogger(__name__)
_ARCHIVE_CODE = re.compile(r"[a-z_]+(?::[a-z_]+)*")


def archive_code(reason: str | None) -> str:
    """存档失败或未知的固定短码（0.6.4.2）：取「stage:reason」或适配层短码（如 material_columns），
    丢掉其后的中文说明；不是固定短码的一律记 unspecified，不把原文或链接写进日志与群消息。"""
    head = (reason or "").split("：", 1)[0].strip()
    return head if _ARCHIVE_CODE.fullmatch(head) else "unspecified"
READ_FAILURE_NOTICE = timedelta(hours=1)
WHOLE = "整封"
UNREADABLE = "邮件读不出，交人工"
ATTACHMENTS = "申请含附件 / 图片未解析，交人工"
NOT_UNIQUE = "申请邮件不唯一，交人工"
ORPHAN = "申请已占用但未完成：需人工核对"
PARTIAL = "重启前本批未处理完，未发出的条目需人工核对"
NO_SEPARATION = "新写部分与原文之间没有分隔，切不准，交人工"
LOGIN_WAIT = "明道云登录失效，下一轮重试"
PENDING_GUARDIAN = "pending_guardian"  # 测试单回读不一致：保留不删，待守望者核对
# 0.7.0（G699）：测试单回读一致后不再由机器人删除，台账记「待人工删除」（status 为自由文本，不改表结构与 SCHEMA_VERSION）。
MANUAL_DELETE = "manual_delete"
# 静默失败检测（0.6.2，G659）：本轮新入索引至少这么多封、且解析不出发件人的超过一半，本轮不算读成功。
SENDER_CHECK_MIN = 10
SENDER_PARSE_NOTICE = "sender-parse-failing"


def with_hints(plan: Plan | None, parsed: Parsed) -> Plan | None:
    """0.6.4（G684）：整封解析提示（如结构存疑）写进每条的「自动调整」，群汇报随条目附上，不额外 @。"""
    if plan is None or not parsed.hints:
        return plan
    return replace(plan, items=tuple(replace(item, adjustments=tuple(dict.fromkeys((*item.adjustments, *parsed.hints))))
                                     for item in plan.items))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _item_json(item: PlanItem) -> str:
    return json.dumps({"key": item.key, "name": item.name, "country": item.country,
                       "policy_type": item.policy_type, "benefit_type": item.benefit_type,
                       "company": item.company, "values": dict(item.values),
                       "shift_days": item.shift_days, "original_start": item.original_start,
                       "original_end": item.original_end, "draft_index": item.draft_index,
                       "approval_url": item.approval_url, "adjustments": list(item.adjustments)},
                      ensure_ascii=False, default=str)


def _item_from_ledger(row: Any) -> PlanItem:
    """重启后从台账还原条目（payload 为 None）；回读端口须能按 values 核对，做不到就返回 Failed/Unknown。"""
    data = json.loads(row["item_json"] or "{}")
    return PlanItem(key=row["item_key"], name=row["name"], country=data.get("country"),
                    policy_type=data.get("policy_type"), benefit_type=data.get("benefit_type"),
                    values=data.get("values") or {}, buildable=True, company=data.get("company"),
                    shift_days=data.get("shift_days"), original_start=data.get("original_start"),
                    original_end=data.get("original_end"), draft_index=data.get("draft_index"),
                    approval_url=data.get("approval_url"),
                    adjustments=tuple(str(a) for a in data.get("adjustments") or ()))


class Engine:
    def __init__(
        self, settings: ApprovalSettings, ledger: Ledger, *,
        open_mail: Callable[[], AbstractContextManager[MailReader]],
        parser: ParserPort, mingdao: MingdaoPort, archive: ArchivePort, reporter: ReportPort,
        markdown: Callable[[Mapping[str, Any]], str] | None = None,
        now: Callable[[], datetime] = utcnow,
        filler: Any = None,
    ) -> None:
        self.settings = settings
        self.mode = Mode(settings.mode)
        self.ledger = ledger
        self.open_mail = open_mail
        self.parser = parser
        self.mingdao = mingdao
        self.archive = archive
        self.reporter = reporter
        self.markdown = markdown
        self.now = now
        self.filler = filler          # FillPort（0.6.4 模型补全）；None 时不补全
        self.owner = settings.owner_address.casefold()
        self._login_down = False      # 同一次登录失效只报一次（审核 #5b）
        self._login_checked: bool | None = None
        self._round: Counter = Counter()

    # ---------- 一轮 ----------
    def run_once(self) -> None:
        if self.mode is Mode.OFF:
            return
        started = time.monotonic()
        self._round = Counter()
        added: dict[str, int] = {}
        parsed: dict[str, int] = {}
        opened: list[Any] = []
        ok = False
        try:
            self._login_checked = None
            if self.mode is not Mode.DRYRUN:
                self.recover()
            try:
                with self.open_mail() as reader:
                    opened.append(reader)
                    validity = sync_index(reader, self.ledger, self.report, added=added, parsed=parsed)
                    if not self._senders_sane(validity, added, parsed):
                        return
                    if self.mode is Mode.DRYRUN:
                        drill.run(self, reader, validity)
                    else:
                        self._approvals(reader, validity)
            except MailError:
                _LOG.warning("approval_read_failed count=1")
                self._read_failed()
                return
            ok = True
            self._read_ok()
        finally:
            self._log_round(started, added, parsed, opened, ok)

    def _senders_sane(self, validity: Mapping[str, int], added: Mapping[str, int],
                      parsed: Mapping[str, int]) -> bool:
        """本轮新入索引的头部多数解析不出发件人时，不能当成「没有同意」（0.6.2，G659）。

        本轮不判同意、不回放、不写演练汇总；把本轮有新入的文件夹清空，下一轮从头重读。
        告警只发一次，直到某轮检测通过才清除，避免每轮刷屏。
        """
        total = sum(added.values())
        blank = total - sum(parsed.values())
        if total < SENDER_CHECK_MIN:
            return True
        if blank * 2 <= total:
            self.ledger.clear_notice(SENDER_PARSE_NOTICE)
            return True
        _LOG.warning("approval_sender_parse_failing parsed=%d total=%d", total - blank, total)
        for folder, count in added.items():
            if count:
                self.ledger.reset_folder(folder, validity[folder])
        if self.ledger.notice_once(SENDER_PARSE_NOTICE, self.now()):
            self.report(SenderParseFailing(total - blank, total))
        return False

    def tally(self, key: str, count: int = 1) -> None:
        """本轮计数（每轮一行 info 日志用，只计数不记内容）。"""
        self._round[key] += count

    def _log_round(self, started: float, added: Mapping[str, int], parsed: Mapping[str, int], opened: list[Any],
                   ok: bool) -> None:
        """每轮一行 info（0.6.1，G640 / G655）：只写档位与计数，不写邮件内容、地址或编号。
        0.6.2（G659）：按文件夹加记本轮新入索引中解析出发件人的封数（sent_sender_parsed / inbox_sender_parsed）。"""
        try:
            commands = getattr(opened[0], "commands", None) if opened else 0
            _LOG.info(
                "approval_round mode=%s sent_total=%d sent_new=%d sent_sender_parsed=%d inbox_total=%d inbox_new=%d "
                "inbox_sender_parsed=%d approved=%d "
                "replayed=%d replay_limit=%d not_built=%d imap_commands=%s elapsed_s=%.1f read_ok=%d",
                self.mode.value, self.ledger.header_count("sent"), added.get("sent", 0), parsed.get("sent", 0),
                self.ledger.header_count("inbox"), added.get("inbox", 0), parsed.get("inbox", 0),
                self._round["approved"],
                self.ledger.replay_parsed(), self.settings.replay_limit, self._round["not_built"],
                "unknown" if commands is None else int(commands), time.monotonic() - started, int(ok))
        except Exception:
            _LOG.warning("approval_round_log_failed count=1")

    def login_ready(self) -> bool:
        """明道云登录是否可用（审核 #5b）：每轮至多查一次；失效且重登一次未成功时报一次「明道云登录失效」。
        端口没有 ready 时视为可用。"""
        if self._login_checked is not None:
            return self._login_checked
        check = getattr(self.mingdao, "ready", None)
        try:
            ok = True if check is None else bool(check())
        except Exception:
            ok = False
        if not ok and not self._login_down:
            # G682：台账记一条（按 UTC 日期，同日至多报一次，重启后也不重报），日志留发送结果。
            if self.ledger.notice_once(f"login-down:{self.now().date().isoformat()}", self.now()):
                sent = self.report(LoginDown())
                _LOG.warning("approval_login_down reported=%d", int(sent))
        self._login_down = not ok
        self._login_checked = ok
        return ok

    def report(self, event: Any) -> bool:
        """返回是否已交出（汇报端口返回 False 或抛异常即 False；返回 None 的端口视为已交出）。"""
        if isinstance(event, NotBuilt):
            self.tally("not_built", len(event.reasons))
            self._log_not_built(event)
        try:
            result = self.reporter.report(event)
        except Exception:
            _LOG.warning("approval_report_failed kind=%s", type(event).__name__)
            return False
        return result is not False

    def _log_not_built(self, event: NotBuilt) -> None:
        """0.6.4（G684）：每条不建原因写一行 warning（只写码：归类 + 原因指纹，不写原文），原因文字写台账。"""
        rows = []
        for (item, reason), category in zip(event.reasons, event.categories, strict=False):
            code = f"{category}:{hashlib.sha256(reason.encode('utf-8')).hexdigest()[:8]}"
            _LOG.warning("approval_not_built code=%s", code)
            rows.append((item, code, reason))
        try:
            self.ledger.log_not_built(event.reply_id, event.application_id, rows, self.now())
        except Exception:
            _LOG.warning("approval_not_built_log_failed count=1")

    def _read_failed(self) -> None:
        now = self.now()
        since, notified = self.ledger.read_failed(now)
        if not notified and now - since >= READ_FAILURE_NOTICE:
            self.ledger.mark_read_notified()
            self.report(ReadFailing(since))

    def _read_ok(self) -> None:
        state = self.ledger.read_ok()
        if state and state[1]:
            self.report(ReadRecovered(state[0], self.now()))

    # ---------- 收尾（审核 P1-1）：每轮开头扫台账，单线程下此刻没有进行中的申请 ----------
    def recover(self) -> None:
        for row in self.ledger.sends():
            status = row["status"]
            if status not in ("sent", "created", "deleting") and not (status == "match" and row["test"]):
                continue
            item = _item_from_ledger(row)
            app = self.ledger.application_row(row["scope"], row["application_id"])
            authored = app["authored"] if app is not None else ""
            if status == "sent":
                # 发出后结果不明：不重发，只按名称回读一次并汇报。
                self.ledger.update_send(row["id"], "unknown", self.now(), detail="重启前结果未知")
                self.report(ResultUnknown(row["application_id"], row["name"], self._lookup(item), authored))
            elif status == "created":
                # 回读一致时测试单记「待人工删除」（G699），不调用删除。
                self._readback(row["id"], row["application_id"], item, row["record_id"], bool(row["test"]), authored)
            elif status == "match":
                # 旧版本留下的「测试单回读一致、尚未删除」：改记待人工删除，不调用删除（G699）。建成汇报此前已发。
                self.ledger.update_send(row["id"], MANUAL_DELETE, self.now())
                _LOG.warning("approval_test_manual_delete send=%d from=match", row["id"])
            else:  # deleting：旧版本的删除请求可能已发出，不重发
                self.ledger.update_send(row["id"], "delete_unknown", self.now(), detail="重启前删除结果未知")
                self.report(TestDeleteResult(row["name"], row["record_id"], "unknown", "重启前删除结果未知，不重发"))
        for app in self.ledger.unfinished_applications():
            sends = [r for r in self.ledger.sends()
                     if r["application_id"] == app["application_id"] and r["scope"] == app["scope"]]
            planned = self.ledger.planned(app["scope"], app["application_id"])
            covered = {r["name"] for r in sends} | self.ledger.announced(app["scope"], app["application_id"])
            # 补报只看是否还有既无发送记录、也未公告的条目（第三轮 E 项）；停写后逐条公告的也算已收尾。
            complete = planned is not None and all(name in covered for name in planned)
            if not complete:
                self.report(NotBuilt(app["reply_id"], app["application_id"],
                                     ((WHOLE, PARTIAL if sends else ORPHAN),), app["authored"]))
            self.ledger.finish_application(app["scope"], app["application_id"])

    # ---------- 测试 / 正式：挑回复 ----------
    def _approvals(self, reader: MailReader, validity: dict[str, int]) -> None:
        scope = self.mode.value
        if self.mode is Mode.TEST:
            rows = []
            for target in self.settings.targets:
                row = self.ledger.find("sent", target)
                if row is None:
                    if self.ledger.notice_once(f"target-missing:{scope}:{target}", self.now()):
                        self.report(NotApproved(target, "登记目标在「已发送」中未找到"))
                    continue
                rows.append(row)
        else:
            targets = set(self.settings.targets)
            since = self.settings.live_since
            rows = [row for row in self.ledger.headers("sent")
                    if row.sender == self.owner and row.sent_at is not None and since is not None
                    and row.sent_at > since and row.message_id and row.message_id not in targets]
        seen: set[str] = set()
        for row in rows:
            # 「已发送」里同一 Message-ID 可有多份副本（S-0-2），同一封只处理一次。
            if not row.message_id or row.message_id in seen:
                continue
            seen.add(row.message_id)
            if self.ledger.reply_done(scope, row.message_id):
                continue
            try:
                self._handle(reader, validity, scope, row)
            except MailUnavailable:
                raise  # 连接层：整轮重试
            except MailError:
                # 单封确定读不出：登记交人工，提示一次，继续下一封（审核 P1-7）。
                self.report(NotBuilt(row.message_id, None, ((WHOLE, UNREADABLE),)))
                self.ledger.mark_reply(scope, row.message_id, "unreadable", self.now())

    def _handle(self, reader: MailReader, validity: dict[str, int], scope: str, row: HeaderRow) -> None:
        reply = row.message_id
        explicit = self.mode is Mode.TEST
        if row.sender != self.owner:
            self.report(NotApproved(reply, "非产品负责人发件"))
            self.ledger.mark_reply(scope, reply, "not_owner", self.now())
            return
        verdict = judge_reply(reader.body_parts("sent", validity["sent"], row.uid))
        if verdict.approved:
            self.tally("approved")
        if not verdict.approved:
            if explicit or verdict.mentions_agree:
                # 只带固定原因，不带回复正文（审核 #9）。
                self.report(NotApproved(reply, verdict.reason))
            self.ledger.mark_reply(scope, reply, "not_approved", self.now())
            return
        authored = verdict.authored or ""

        def stop(reason: str, outcome: str, app_id: str | None) -> None:
            self.report(NotBuilt(reply, app_id, ((WHOLE, reason),), authored))
            self.ledger.mark_reply(scope, reply, outcome, self.now())

        app_row = self.ledger.find("inbox", row.in_reply_to) if row.in_reply_to else None
        if app_row is None or not app_row.message_id:
            return stop("找不到所回复的收件箱申请邮件", "unmatched", None)
        app_id = app_row.message_id
        if self.ledger.count("inbox", app_id) > 1:
            return stop(NOT_UNIQUE, "not_unique", app_id)
        if self.ledger.application_claimed(scope, app_id):
            return stop("该申请已处理过，重复同意不再建单", "duplicate", app_id)
        if self.ledger.stop_active() is not None:
            # 不占用申请：守望者清除停写位后下一轮自动续上。
            if self.ledger.notice_once(f"stop:{scope}:{reply}", self.now()):
                self.report(NotBuilt(reply, app_id, ((WHOLE, "停写位生效，待守望者核实清除后再处理"),), authored))
            return
        if self.mode is Mode.TEST and self.ledger.test_sends_since_reset() >= 1:
            return stop("测试档已建过 1 张，本轮不再建", "test_quota", app_id)
        day = self.now().date().isoformat()
        if self.ledger.parses_on(day) >= self.settings.daily_parse_limit:
            # 不占用申请，次日自动续上；当日只提示一次。
            if self.ledger.notice_once(f"parse-limit:{day}", self.now()):
                self.report(DailyParseLimit(day, self.settings.daily_parse_limit))
            return
        if reader.attachments("inbox", validity["inbox"], app_row.uid):
            # 0.7.0（060 P2 隐私项）：此处提前返回跳过了原文比对；新写部分若粘贴了申请原文，或正文读不出无法比对，
            # 群汇报不附新写部分（仍写「已判同意」）。连接层异常照常整轮重试。
            try:
                body = request_text(reader.body_parts("inbox", validity["inbox"], app_row.uid))
                pasted = not body.strip() or contains_original(verdict.authored_parts, body)
            except MailUnavailable:
                raise
            except MailError:
                pasted = True
            if pasted:
                authored = ""
            return stop(ATTACHMENTS, "attachments", app_id)
        raw = request_text(reader.body_parts("inbox", validity["inbox"], app_row.uid))
        if not raw.strip():
            return stop("申请邮件没有可读正文", "no_body", app_id)
        if contains_original(verdict.authored_parts, raw):
            self.report(NotApproved(reply, NO_SEPARATION))
            self.ledger.mark_reply(scope, reply, "no_separation", self.now())
            return
        if not self.login_ready():
            # 登录失效：不占用申请、不记已处理，下一轮重试（审核 #5b）。0.6.4：每封申请留一次群提示。
            if self.ledger.notice_once(f"login-wait:{scope}:{reply}", self.now()):
                self.report(NotBuilt(reply, app_id, ((WHOLE, LOGIN_WAIT),), authored))
            return
        text = redact(raw)
        # 之后不再读邮箱：占用申请、计数解析在同一事务里先落盘。
        self.ledger.claim_application(scope, app_id, reply, self.now(), authored)
        today = self.now().date()  # 测试 / 正式档以真实当天为基准（G622）
        parsed = self.parse(text, today)
        if parsed.failure or not parsed.drafts:
            self.report(NotBuilt(reply, app_id, ((WHOLE, parsed.failure or "没有解析出政策"),), authored))
        else:
            plan = self.plan(parsed, today)
            parsed, plan = self.fill(text, parsed, plan, today)
            # 0.9.0（#270 S-1-1）：范围用语 / 多个时长触发时由模型逐条说明适用范围、节目包行与充值档，guard 硬校验。
            parsed, plan, expansion = run_expansion(self, text, parsed, plan, today)
            plan = guard_plan(with_hints(plan, parsed), parsed, text, expansion)
            if plan is None:
                self.report(NotBuilt(reply, app_id, ((WHOLE, "建单前置核对异常"),), authored))
            else:
                batch = ArchiveBatch(app_id, text, authored, plan.items)
                if self.mode is Mode.TEST:
                    self._test(reply, batch, plan, parsed)
                else:
                    self._live(reply, batch, plan, parsed)
        self.ledger.finish_application(scope, app_id)

    # ---------- 端口调用（异常一律走保守方向） ----------
    def parse(self, text: str, today: date) -> Parsed:
        try:
            return self.parser.parse(text, today)
        except Exception:
            return Parsed((), failure="解析异常")

    def plan(self, parsed: Parsed, today: date) -> Plan | None:
        try:
            return self.mingdao.plan(parsed.drafts, self.mode, parsed.country, today, parsed.original_dates)
        except Exception:
            _LOG.warning("approval_plan_failed count=1")
            return None

    def fill(self, text: str, parsed: Parsed, plan: Plan | None, today: date) -> tuple[Parsed, Plan | None]:
        """模型补全（0.6.4，G673）：对字段不全 / 不确定 / 待确认 / 保守项的条目补字段，补全后重走解析校验与
        明道云侧全部门禁（重新 plan）。补不出、调用失败或超出每日解析上限的条目保持不建（交人工）。
        测试 / 正式档每次模型调用计入每日解析上限；演练档与回放解析同口径，不计入。"""
        refill = getattr(self.parser, "refill", None)
        if self.filler is None or plan is None or refill is None:
            return parsed, plan
        from ..pipeline import _FIELD_LABELS
        from .fill import DOWNGRADE, F6_BASIS, accept, adjustment_lines, fill_fields

        fills: dict[int, dict[str, tuple[Any, str]]] = {}
        failures: dict[int, str] = {}
        for item in plan.items:
            fields = fill_fields(item)
            index = item.draft_index
            if not fields or index is None or index in fills:
                continue
            snapshot = self._snapshot(parsed, index)
            history, defaults = self._history(item, parsed, fields)
            chosen: dict[str, tuple[Any, str]] = {}
            # F6：赠送时长的「降包用户取消优惠」原文未写时，取同公司历史政策的取值，不问模型。
            if DOWNGRADE in fields and history.get(DOWNGRADE) in ("是", "否") and (
                    item.benefit_type or snapshot["values"].get("benefit_type")) == "赠送时长":
                chosen[DOWNGRADE] = (history[DOWNGRADE], F6_BASIS)
            missing = tuple(f for f in fields if f not in chosen)
            if missing:
                if self.mode is not Mode.DRYRUN:
                    day = self.now().date().isoformat()
                    if self.ledger.parses_on(day) >= self.settings.daily_parse_limit:
                        failures[index] = "已达每日解析上限，模型补全未做"
                        continue
                    self.ledger.count_parse(self.now())
                request = FillRequest(item.key, text, snapshot["values"], missing, history, defaults,
                                      snapshot["candidates"])
                try:
                    result = self.filler.fill(request)
                except Exception:
                    result = Unknown("模型补全异常")
                self.tally("filled_calls")
                got = accept(result, request)
                if not got:
                    failures[index] = "模型补全未补出，交人工"
                    if not chosen:
                        continue
                chosen.update(got)
            fills[index] = chosen
        if fills:
            try:
                refilled = refill(parsed, fills, today)
                replanned = self.plan(refilled, today)
            except Exception:
                _LOG.warning("approval_refill_failed count=1")
                replanned = None
            if replanned is not None:
                parsed, plan = refilled, replanned
        items = []
        for item in plan.items:
            index = item.draft_index
            if index in fills and item.buildable:
                lines = adjustment_lines(fills[index], _FIELD_LABELS)
                item = replace(item, adjustments=tuple(dict.fromkeys((*item.adjustments, *lines))))
            elif index in failures and not item.buildable and not item.duplicate:
                why = f"{item.reason or item.reason_code or '不满足建单条件'}（{failures[index]}）"
                item = replace(item, reason=why, reason_code=item.reason_code or why)
            items.append(item)
        return parsed, replace(plan, items=tuple(items))

    def _snapshot(self, parsed: Parsed, index: int) -> dict[str, Any]:
        snapshot = getattr(self.parser, "snapshot", None)
        try:
            data = snapshot(parsed, index) if snapshot is not None else None
        except Exception:
            data = None
        data = data if isinstance(data, dict) else {}
        return {"values": data.get("values") or {}, "candidates": data.get("candidates") or {}}

    def _history(self, item: PlanItem, parsed: Parsed, fields) -> tuple[dict, dict]:
        lookup = getattr(self.mingdao, "history", None)
        if lookup is None:
            return {}, {}
        try:
            history, defaults = lookup(item, parsed.country, tuple(fields))
            return dict(history or {}), dict(defaults or {})
        except Exception:
            _LOG.warning("approval_history_failed count=1")
            return {}, {}

    def eligible(self, plan: Plan, parsed: Parsed) -> tuple[list[PlanItem], list[tuple[str, str]]]:
        names = Counter(name_key(item.name) for item in plan.items)
        originals = parsed.original_dates
        ok, reasons = [], []
        for item in plan.items:
            if not item.buildable:
                reason = item.reason or item.reason_code or "不满足建单条件"
                if item.reason_code and reason_category(item.reason_code) != reason_category(reason):
                    reason = f"{item.reason_code}｜{reason}"
            elif item.duplicate:
                reason = "平台已有同名记录"
            elif names[name_key(item.name)] > 1:
                reason = "同一申请内有重名条目"
            elif self.mode is Mode.TEST and not item.name.startswith(TEST_PREFIX):
                reason = "测试单名称缺「【测试】」前缀"
            elif self.mode is Mode.TEST and item.shift_days is None:
                reason = "测试单日期未平移到今天起算"
            elif self.mode is Mode.TEST and not (
                item.draft_index is not None and 0 <= item.draft_index < len(originals)
                and (item.original_start, item.original_end) == tuple(originals[item.draft_index])
            ):
                # 原始起止日期逐条绑定：本条的平移基准须等于本条草稿的原始日期（审核 #4）。
                reason = "测试单平移基准不是本条的原始日期"
            elif self.mode is Mode.LIVE and item.shift_days is not None:
                reason = "正式单不得平移日期"
            elif self.mode is Mode.LIVE and item.name.startswith(TEST_PREFIX):
                reason = "正式单名称不得带「【测试】」前缀"
            else:
                ok.append(item)
                continue
            reasons.append((item.name or item.key, reason))
        return ok, reasons

    def _publish(self, batch: ArchiveBatch, test: bool):
        try:
            result = self.archive.publish(batch, test)
        except Exception:
            result = Unknown("call_exception")
        if isinstance(result, Link):
            self.report(ArchiveOutcome(batch.application_id, test, "published", result.url))
        elif isinstance(result, Failed):
            _LOG.warning("approval_archive outcome=failed stage_reason=%s", archive_code(result.reason))
            self.report(ArchiveOutcome(batch.application_id, test, "failed", reason=result.reason))
        else:
            result = result if isinstance(result, Unknown) else Unknown("unrecognized")
            _LOG.warning("approval_archive outcome=unknown stage_reason=%s", archive_code(result.reason))
            self.report(ArchiveOutcome(batch.application_id, test, "unknown", reason=result.reason))
        return result

    def _create_one(self, scope: str, reply: str, batch: ArchiveBatch, item: PlanItem, test: bool,
                    approval_url: str | None) -> tuple[int, str, bool] | None:
        """登记「已发送」→ create（只发一次）→ 回读。建成返回 (登记号, 记录 ID, 回读是否一致)，否则 None。"""
        app_id = batch.application_id
        if not approval_url:
            # 测试单与正式单都填本批存档链接（G610）；链接为空直接判失败，不调用 create、不占额度。
            self._not_built(reply, batch, ((item.name, "存档链接为空，未建"),))
            return None
        # 链接随条目落台账：重启后回读端口凭 values 与它还原拟写入值（S-1-4）。
        item = replace(item, approval_url=approval_url)
        send_id = self.ledger.register_send(scope, app_id, item.key, item.name, test, self.now(),
                                            country=item.country, company=item.company, item_json=_item_json(item))
        try:
            result = self.mingdao.create(item, approval_url)
        except Exception:
            result = Unknown("建单调用异常")
        if isinstance(result, Failed):
            self.ledger.update_send(send_id, "failed", self.now(), detail=result.reason)
            self.report(NotBuilt(reply, app_id, ((item.name, f"建单失败：{result.reason}"),), batch.authored_reply))
            return None
        if not isinstance(result, Created):
            self.ledger.update_send(send_id, "unknown", self.now())
            self.report(ResultUnknown(app_id, item.name, self._lookup(item), batch.authored_reply))
            return None
        record_id = result.record_id
        self.ledger.update_send(send_id, "created", self.now(), record_id=record_id)
        return send_id, record_id, self._readback(send_id, app_id, item, record_id, test, batch.authored_reply)

    def _readback(self, send_id: int, app_id: str, item: PlanItem, record_id: str, test: bool,
                  authored: str) -> bool:
        try:
            check = self.mingdao.readback(record_id, item)
        except Exception:
            check = Unknown("回读调用异常")
        if isinstance(check, Match):
            # 测试单回读一致：台账记「待人工删除」，群汇报写「测试单请人工删除」（G699）；正式单记 match。
            self.ledger.update_send(send_id, MANUAL_DELETE if test else "match", self.now())
            self.report(Built(app_id, item.name, record_id, test, authored,
                              item.shift_days, item.original_start, item.original_end, tuple(item.adjustments)))
            return True
        fields = tuple(check.fields) if isinstance(check, Mismatch) and check.fields else ("回读未完成",)
        self.ledger.set_stop(f"回读不一致：{item.name}", self.now())
        # 测试单回读不一致：保留不删，台账标「待守望者核对」，记下记录 ID 与不一致字段名（不记字段值）。
        status = PENDING_GUARDIAN if test else "mismatch"
        self.ledger.update_send(send_id, status, self.now(), detail="、".join(fields))
        self.report(StopWrite(app_id, item.name, record_id, fields, test))
        return False

    def _lookup(self, item: PlanItem) -> str:
        try:
            found = self.mingdao.lookup(item)
        except Exception:
            return "unknown"
        if isinstance(found, Created):
            return f"found:{found.record_id}"
        return "not_found" if isinstance(found, NotFound) else "unknown"

    def _not_built(self, reply: str, batch: ArchiveBatch, reasons) -> None:
        """逐条公告不建的条目，并登记为已公告（收尾判断用）。先报后记：中断时宁可重报，不漏报。"""
        self.report(NotBuilt(reply, batch.application_id, tuple(reasons), batch.authored_reply))
        self.ledger.announce(self.mode.value, batch.application_id, [name for name, _ in reasons], self.now())

    def _plan_names(self, batch: ArchiveBatch, ok, reasons) -> None:
        names = list(dict.fromkeys([item.name for item in ok] + [name for name, _ in reasons]))
        self.ledger.set_planned(self.mode.value, batch.application_id, names)

    # ---------- 测试档 ----------
    def _test(self, reply: str, batch: ArchiveBatch, plan: Plan, parsed: Parsed) -> None:
        ok, reasons = self.eligible(plan, parsed)
        self._plan_names(batch, ok, reasons)
        if not ok:
            self._not_built(reply, batch, reasons)
            return
        item, rest = ok[0], ok[1:]
        reasons += [(other.name, "测试档每次至多建 1 张") for other in rest]
        if reasons:
            self._not_built(reply, batch, reasons)
            reasons = []
        # 测试批与正式批同一条路：先建【测试】存档，任务审批链接填它；失败或未知整批不建（G610）。
        published = self._publish(batch, True)
        if not isinstance(published, Link):
            why = "【测试】存档失败，本批不建" if isinstance(published, Failed) else "【测试】存档结果未知，本批不建"
            why += f"（{archive_code(published.reason)}）"
            reasons = [(item.name, why), *reasons]
        else:
            # G699：建单、回读后主路不调用删除；回读一致记「待人工删除」，不一致保留并置停写位（审核 P1-6）。
            self._create_one("test", reply, batch, item, True, published.url)
        if reasons:
            self._not_built(reply, batch, reasons)

    # ---------- 正式档 ----------
    def _live(self, reply: str, batch: ArchiveBatch, plan: Plan, parsed: Parsed) -> None:
        ok, reasons = self.eligible(plan, parsed)
        self._plan_names(batch, ok, reasons)
        if ok and self.ledger.stop_active() is not None:
            reasons += [(item.name, "停写位生效") for item in ok]
            ok = []
        if reasons:
            self._not_built(reply, batch, reasons)
            reasons = []
        if ok:
            published = self._publish(batch, False)
            if not isinstance(published, Link):
                why = "存档失败，本批不建" if isinstance(published, Failed) else "存档结果未知，本批不建"
                why += f"（{archive_code(published.reason)}）"
                reasons += [(item.name, why) for item in ok]
                ok = []
            for index, item in enumerate(ok):
                if self.ledger.stop_active() is not None:
                    reasons += [(other.name, "停写位生效，本批余项不建") for other in ok[index:]]
                    break
                self._create_one("live", reply, batch, item, False, published.url)
        if reasons:
            self._not_built(reply, batch, reasons)
