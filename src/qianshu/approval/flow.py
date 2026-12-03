"""060 主路：由「已发送」同意回复驱动的单线程建单（Trace #221 §0、附录 A1–A3）。

一轮 run_once：只读同步头部索引 → 按档位挑回复 → 关键词判同意 → 找所回复的收件箱申请 →
解析 → plan → 演练（写入 0）/ 测试（至多 1 张，建后删一次）/ 正式（存档后逐条串行建单）。
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from datetime import date, datetime, timedelta, timezone
from typing import Any

from ..config import ApprovalSettings
from ..mail.imap import MailError
from ..mail.message import request_text
from . import drill
from .judge import judge_reply
from .ledger import HeaderRow, Ledger
from .mailbox import sync_index
from .redact import redact_quoted_headers
from .ports import (
    TEST_PREFIX, ArchiveBatch, ArchiveOutcome, ArchivePort, Built, Created, DailyParseLimit, Failed, Link,
    MailReader, Match, MingdaoPort, Mode, NotApproved, NotBuilt, NotFound, Parsed, ParserPort, Plan, PlanItem,
    ReadFailing, ReadRecovered, ReportPort, ResultUnknown, StopWrite, TestDeleteResult, Unknown, reason_category,
)

_LOG = logging.getLogger(__name__)
READ_FAILURE_NOTICE = timedelta(hours=1)
WHOLE = "整封"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Engine:
    def __init__(
        self, settings: ApprovalSettings, ledger: Ledger, *,
        open_mail: Callable[[], AbstractContextManager[MailReader]],
        parser: ParserPort, mingdao: MingdaoPort, archive: ArchivePort, reporter: ReportPort,
        markdown: Callable[[Mapping[str, Any]], str] | None = None,
        now: Callable[[], datetime] = utcnow,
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
        self.owner = settings.owner_address.casefold()

    # ---------- 一轮 ----------
    def run_once(self) -> None:
        if self.mode is Mode.OFF:
            return
        try:
            with self.open_mail() as reader:
                validity = sync_index(reader, self.ledger, self.report)
                if self.mode is Mode.DRYRUN:
                    drill.run(self, reader, validity)
                else:
                    self._approvals(reader, validity)
        except MailError:
            _LOG.warning("approval_read_failed count=1")
            self._read_failed()
            return
        self._read_ok()

    def report(self, event: Any) -> None:
        try:
            self.reporter.report(event)
        except Exception:
            _LOG.warning("approval_report_failed kind=%s", type(event).__name__)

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
            self._handle(reader, validity, scope, row)

    def _handle(self, reader: MailReader, validity: dict[str, int], scope: str, row: HeaderRow) -> None:
        reply = row.message_id
        explicit = self.mode is Mode.TEST
        if row.sender != self.owner:
            self.report(NotApproved(reply, "非产品负责人发件"))
            self.ledger.mark_reply(scope, reply, "not_owner", self.now())
            return
        verdict = judge_reply(reader.body_parts("sent", validity["sent"], row.uid))
        if not verdict.approved:
            if explicit or verdict.mentions_agree:
                self.report(NotApproved(reply, verdict.reason, verdict.authored))
            self.ledger.mark_reply(scope, reply, "not_approved", self.now())
            return
        authored = verdict.authored or ""
        app_row = self.ledger.find("inbox", row.in_reply_to) if row.in_reply_to else None
        if app_row is None or not app_row.message_id:
            self.report(NotBuilt(reply, None, ((WHOLE, "找不到所回复的收件箱申请邮件"),), authored))
            self.ledger.mark_reply(scope, reply, "unmatched", self.now())
            return
        app_id = app_row.message_id
        if self.ledger.application_claimed(scope, app_id):
            self.report(NotBuilt(reply, app_id, ((WHOLE, "该申请已处理过，重复同意不再建单"),), authored))
            self.ledger.mark_reply(scope, reply, "duplicate", self.now())
            return
        if self.ledger.stop_active() is not None:
            # 不占用申请：守望者清除停写位后下一轮自动续上。
            if self.ledger.notice_once(f"stop:{scope}:{reply}", self.now()):
                self.report(NotBuilt(reply, app_id, ((WHOLE, "停写位生效，待守望者核实清除后再处理"),), authored))
            return
        if self.mode is Mode.TEST and self.ledger.test_sends_since_reset() >= 1:
            self.report(NotBuilt(reply, app_id, ((WHOLE, "测试档已建过 1 张，本轮不再建"),), authored))
            self.ledger.mark_reply(scope, reply, "test_quota", self.now())
            return
        day = self.now().date().isoformat()
        if self.ledger.parses_on(day) >= self.settings.daily_parse_limit:
            # 不占用申请，次日自动续上；当日只提示一次。
            if self.ledger.notice_once(f"parse-limit:{day}", self.now()):
                self.report(DailyParseLimit(day, self.settings.daily_parse_limit))
            return
        text = redact_quoted_headers(request_text(reader.body_parts("inbox", validity["inbox"], app_row.uid)))
        if not text.strip():
            self.report(NotBuilt(reply, app_id, ((WHOLE, "申请邮件没有可读正文"),), authored))
            self.ledger.mark_reply(scope, reply, "no_body", self.now())
            return
        # 之后不再读邮箱：占用申请、计数解析在同一事务里先落盘。
        self.ledger.claim_application(scope, app_id, reply, self.now())
        today = self.now().date()  # 测试 / 正式档以真实当天为基准（G622）
        parsed = self.parse(text, today)
        if parsed.failure or not parsed.drafts:
            self.report(NotBuilt(reply, app_id, ((WHOLE, parsed.failure or "没有解析出政策"),), authored))
            return
        plan = self.plan(parsed, today)
        if plan is None:
            self.report(NotBuilt(reply, app_id, ((WHOLE, "建单前置核对异常"),), authored))
            return
        batch = ArchiveBatch(app_id, text, authored, plan.items)
        if self.mode is Mode.TEST:
            self._test(reply, batch, plan)
        else:
            self._live(reply, batch, plan)

    # ---------- 端口调用（异常一律走保守方向） ----------
    def parse(self, text: str, today: date) -> Parsed:
        try:
            return self.parser.parse(text, today)
        except Exception:
            return Parsed((), failure="解析异常")

    def plan(self, parsed: Parsed, today: date) -> Plan | None:
        try:
            return self.mingdao.plan(parsed.drafts, self.mode, parsed.country, today)
        except Exception:
            _LOG.warning("approval_plan_failed count=1")
            return None

    def eligible(self, plan: Plan) -> tuple[list[PlanItem], list[tuple[str, str]]]:
        names = Counter(item.name for item in plan.items)
        ok, reasons = [], []
        for item in plan.items:
            if not item.buildable:
                reason = item.reason or item.reason_code or "不满足建单条件"
                if reason_category(item.reason_code) != reason_category(reason):
                    reason = f"{item.reason_code}｜{reason}"
            elif item.duplicate:
                reason = "平台已有同名记录"
            elif names[item.name] > 1:
                reason = "同一申请内有重名条目"
            elif self.mode is Mode.TEST and not item.name.startswith(TEST_PREFIX):
                reason = "测试单名称缺「【测试】」前缀"
            elif self.mode is Mode.TEST and item.shift_days is None:
                reason = "测试单日期未平移到今天起算"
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
            result = Unknown("存档调用异常")
        if isinstance(result, Link):
            self.report(ArchiveOutcome(batch.application_id, test, "published", result.url))
        elif isinstance(result, Failed):
            self.report(ArchiveOutcome(batch.application_id, test, "failed", reason=result.reason))
        else:
            result = result if isinstance(result, Unknown) else Unknown("存档返回无法识别")
            self.report(ArchiveOutcome(batch.application_id, test, "unknown", reason=result.reason))
        return result

    def _create_one(self, scope: str, reply: str, batch: ArchiveBatch, item: PlanItem, test: bool,
                    approval_url: str | None) -> str | None:
        """登记「已发送」→ create（只发一次）→ 回读。返回记录 ID（建成时），否则 None。"""
        app_id = batch.application_id
        if not approval_url:
            # 测试单与正式单都填本批存档链接（G610）；链接为空直接判失败，不调用 create、不占额度。
            self.report(NotBuilt(reply, app_id, ((item.name, "存档链接为空，未建"),), batch.authored_reply))
            return None
        send_id = self.ledger.register_send(scope, app_id, item.key, item.name, test, self.now())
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
        try:
            check = self.mingdao.readback(record_id, item)
        except Exception:
            check = Unknown("回读调用异常")
        if isinstance(check, Match):
            self.ledger.update_send(send_id, "match", self.now())
            self.report(Built(app_id, item.name, record_id, test, batch.authored_reply,
                              item.shift_days, item.original_start, item.original_end))
        else:
            fields = check.fields if hasattr(check, "fields") else ("回读未完成",)
            self.ledger.set_stop(f"回读不一致：{item.name}", self.now())
            self.ledger.update_send(send_id, "mismatch", self.now(), detail="、".join(fields))
            self.report(StopWrite(app_id, item.name, record_id, tuple(fields)))
        return record_id

    def _lookup(self, item: PlanItem) -> str:
        try:
            found = self.mingdao.lookup(item)
        except Exception:
            return "unknown"
        if isinstance(found, Created):
            return f"found:{found.record_id}"
        return "not_found" if isinstance(found, NotFound) else "unknown"

    # ---------- 测试档 ----------
    def _test(self, reply: str, batch: ArchiveBatch, plan: Plan) -> None:
        ok, reasons = self.eligible(plan)
        if not ok:
            self.report(NotBuilt(reply, batch.application_id, tuple(reasons), batch.authored_reply))
            return
        item, rest = ok[0], ok[1:]
        reasons += [(other.name, "测试档每次至多建 1 张") for other in rest]
        # 测试批与正式批同一条路：先建【测试】存档，任务审批链接填它；失败或未知整批不建（G610）。
        published = self._publish(batch, True)
        if not isinstance(published, Link):
            why = "【测试】存档失败，本批不建" if isinstance(published, Failed) else "【测试】存档结果未知，本批不建"
            reasons = [(item.name, why), *reasons]
        else:
            record_id = self._create_one("test", reply, batch, item, True, published.url)
            if record_id is not None:
                self._delete_once(item, record_id)
        if reasons:
            self.report(NotBuilt(reply, batch.application_id, tuple(reasons), batch.authored_reply))

    def _delete_once(self, item: PlanItem, record_id: str) -> None:
        try:
            result = self.mingdao.delete_test(record_id, item.name)
        except Exception:
            result = Unknown("删除调用异常")
        outcome = {"Deleted": "deleted", "Failed": "failed"}.get(type(result).__name__, "unknown")
        reason = getattr(result, "reason", "")
        row = next((r for r in reversed(self.ledger.sends()) if r["record_id"] == record_id), None)
        if row is not None:
            self.ledger.update_send(row["id"], f"delete_{outcome}", self.now(),
                                    detail=(row["detail"] or "") + (f"｜删除：{reason}" if reason else ""))
        self.report(TestDeleteResult(item.name, record_id, outcome, reason))

    # ---------- 正式档 ----------
    def _live(self, reply: str, batch: ArchiveBatch, plan: Plan) -> None:
        ok, reasons = self.eligible(plan)
        if ok and self.ledger.stop_active() is not None:
            reasons += [(item.name, "停写位生效") for item in ok]
            ok = []
        if ok:
            published = self._publish(batch, False)
            if not isinstance(published, Link):
                why = "存档失败，本批不建" if isinstance(published, Failed) else "存档结果未知，本批不建"
                reasons += [(item.name, why) for item in ok]
                ok = []
            for index, item in enumerate(ok):
                if self.ledger.stop_active() is not None:
                    reasons += [(other.name, "停写位生效，本批余项不建") for other in ok[index:]]
                    break
                self._create_one("live", reply, batch, item, False, published.url)
        if reasons:
            self.report(NotBuilt(reply, batch.application_id, tuple(reasons), batch.authored_reply))
