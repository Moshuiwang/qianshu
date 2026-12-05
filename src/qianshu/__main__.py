"""运行飞书群处理服务，或通过同一门禁离线回放一条合成消息。"""

# 监督线程在 setpriv/prlimit 后以隔离脚本模式 exec 同一入口。
# 正常 python -m qianshu 有模块 spec，不进入此分支。
if __name__ == "__main__" and __spec__ is None:
    import sys
    from pathlib import Path

    if len(sys.argv) not in (4, 5) and not (len(sys.argv) == 10 and sys.argv[4] == "--service"):
        raise SystemExit(1)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from qianshu._approval_child import run

    raise SystemExit(run())

import os
import sys


def _guardian_environment_blocked():
    credentials = {"MAIL_USER", "MAIL_PASSWORD", "MINGDAO_ACCOUNT", "MINGDAO_PASSWORD",
                   "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "AI_BACKUP_API_KEY", "OPENAI_API_KEY"}
    return not credentials.isdisjoint(os.environ)


_GUARDIAN_HELP = "守望者命令检测到业务凭据，请使用 scripts/guardian-trial.sh。"
# 2c/2d 部署与巡检用的守望者命令：只用飞书转交配置，不读业务凭据；带业务凭据的环境拒绝运行。
_DEPLOY_COMMANDS = {"--trial-init-archive-ledger", "--trial-halt", "--trial-release-handoff", "--trial-release-group",
                    "--trial-dedupe-request", "--trial-dedupe-status"}
_DEPLOY_HELP = "守望者命令检测到业务凭据，请在不含业务凭据的环境中运行（env -i）。"
if (__name__ == "__main__" and {"--trial-reconcile", "--list-recovery"}.intersection(sys.argv[1:])
        and _guardian_environment_blocked()):
    sys.exit(_GUARDIAN_HELP)
if (__name__ == "__main__" and any(arg.split("=")[0] in _DEPLOY_COMMANDS for arg in sys.argv[1:])
        and _guardian_environment_blocked()):
    sys.exit(_DEPLOY_HELP)

import argparse
import asyncio
import json
import logging
import re
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, timezone
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread, Timer
from uuid import NAMESPACE_OID, uuid5

from dotenv import dotenv_values
from lark_oapi import RequestOption
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

from . import mail
from .config import Config, ConfigError, load_config
from .feishu import Entrance, FeishuService, Message, Report, Settings, State, Window, load_settings
from .feishu.cards import CardLine, DetailPage, detail_pages, interrupted_report_card, result_card
from .feishu.entrance import Application, Attachment, Transport, fingerprint
from .feishu.sdk import _Transport
from .feishu.settings import load_handoff_settings
from .logs import setup_logging
from .parse import EMPTY_DRAFTS_STATUS
from .parse._output import check_output_path
from .parse.companies import DEFAULT_COMPANIES_FILE
from .parse.model import configured_model, load_model_config
from .pipeline import Pipeline


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _tag_dates(path: Path | None) -> dict[str, date]:
    if path is None:
        return {}
    return {name: date.fromisoformat(end) for name, end in _json(path).items()}


_REPORT_HANDLED = DetailPage("")
_LOG = logging.getLogger(__name__)
_REPORT_RETRY_SECONDS = 55 * 60
_MAIL_PREFIX = "mail:"
_MAIL_REQUIRED = ("MAIL_HOST", "MAIL_USER", "MAIL_PASSWORD", "MAIL_APPROVER", "MAIL_TEST_MARKER")
_MAIL_EXTRA = ("MAIL_APPROVER", "MAIL_TEST_MARKER", "MAIL_SENT_FOLDER", "MAIL_PRIVATE_DIR")
_MAIL_CONFIG_ERROR = "邮件轮询配置缺失或不可读，请检查 .env。"
_COMPANIES_FILE_ERROR = "公司对照表文件缺失或不可读，请检查 --companies-file。"
_RAW_OUTPUT_DIR_ERROR = "原始回复目录须为可访问的 0700 目录，请检查 --raw-output-dir。"
_SendReport = Callable[[dict, str, bool, Callable[[], None]], None]


class _EntranceTransport:
    """消费处理器已接管的汇报回执，原样转发入口自行生成的异常卡片。"""

    def __init__(self, transport: Transport, resume_reports: Callable[[], None] | None = None):
        self._transport = transport
        self._resume_reports = resume_reports
        self.react = transport.react
        self.reply = transport.reply
        self.download = transport.download

    def history(self, start: float, end: float) -> Iterable[Message]:
        if self._resume_reports is not None:
            try:
                self._resume_reports()
            except Exception:
                _LOG.warning("汇报续发失败，继续回扫。")
        return self._transport.history(start, end)

    def send_card(self, card: dict) -> str:
        if card == result_card(_REPORT_HANDLED):
            return ""
        return self._transport.send_card(card)


def _send_report_card(
    transport: _Transport, card: dict, request_id: str, check_attempt: Callable[[], None],
) -> None:
    body = (
        CreateMessageRequestBody.builder().receive_id(transport.settings.chat_id)
        .msg_type("interactive").content(json.dumps(card, ensure_ascii=False)).uuid(request_id).build()
    )
    request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    transport._require_window()
    token = asyncio.run(transport._tenant_token())
    option = RequestOption.builder().tenant_access_token(token).build()
    transport._require_window()
    check_attempt()
    response = transport.im.message.create(request, option)
    if not response.success() or not response.data or not response.data.message_id:
        raise RuntimeError("飞书未确认汇报卡片发送成功。")


def _send_trial_message(transport, content, request_id, card, check):
    payload = content if card else {"text": content}
    body = (CreateMessageRequestBody.builder().receive_id(transport.settings.chat_id)
            .msg_type("interactive" if card else "text").content(json.dumps(payload, ensure_ascii=False))
            .uuid(request_id).build())
    request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    token = asyncio.run(transport._tenant_token())
    check()
    response = transport.im.message.create(request, RequestOption.builder().tenant_access_token(token).build())
    if not response.success() or not response.data or not response.data.message_id:
        raise RuntimeError("试运行群消息回执不明。")


class _ReportProcessor:
    def __init__(
        self,
        pipeline: Callable[[Application], tuple[DetailPage, ...]],
        send: _SendReport,
        window: Window,
        state_path: Path,
        *,
        scope: str = "",
        clock: Callable[[], float] = time.time,
        mail_stop: Event | None = None,
        mail_scope: str | None = None,
    ) -> None:
        self.pipeline, self.send, self.window, self.clock = pipeline, send, window, clock
        self.state_path = state_path
        self.mail_stop = mail_stop
        binding = [scope, window.start.isoformat(), window.end.isoformat()]
        self.binding = sha256(json.dumps(binding).encode()).hexdigest()
        self.mail_binding = (
            sha256(json.dumps([*binding, mail_scope]).encode()).hexdigest()
            if mail_scope is not None else None
        )
        if state_path.is_symlink():
            raise ValueError("汇报状态文件须为权限 0600 的私有文件。")
        state_path.touch(mode=0o600, exist_ok=True)
        if not state_path.is_file() or state_path.stat().st_mode & 0o777 != 0o600:
            raise ValueError("汇报状态文件须为权限 0600 的私有文件。")
        with self._write() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS reports (
                    digest TEXT PRIMARY KEY,
                    total_pages INTEGER NOT NULL,
                    sent_pages INTEGER NOT NULL DEFAULT 0,
                    stop_notice_failures INTEGER NOT NULL DEFAULT 0,
                    binding TEXT,
                    expires_at REAL,
                    pages TEXT,
                    notice TEXT,
                    notice_confirmed INTEGER NOT NULL DEFAULT 0,
                    manual_page INTEGER,
                    page_first_attempt REAL,
                    notice_first_attempt REAL
                )
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(reports)")}
            for name, declaration in (
                ("binding", "TEXT"), ("expires_at", "REAL"), ("pages", "TEXT"), ("notice", "TEXT"),
                ("notice_confirmed", "INTEGER NOT NULL DEFAULT 0"), ("manual_page", "INTEGER"),
                ("page_first_attempt", "REAL"), ("notice_first_attempt", "REAL"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE reports ADD COLUMN {name} {declaration}")
            # 更早的记录只有页数。已有快照的旧记录也无法确认 UUID 的首次尝试时刻。
            db.execute("""
                UPDATE reports SET manual_page = sent_pages + 1
                WHERE binding IS NULL AND sent_pages < total_pages AND manual_page IS NULL
            """)
            if "page_first_attempt" not in columns:
                db.execute("""
                    UPDATE reports SET manual_page = sent_pages + 1, pages = NULL, notice = NULL
                    WHERE pages IS NOT NULL
                """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.state_path, autocommit=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete = ON")
        return db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")

    @staticmethod
    def _payload(digest: str, suffix: int | str, card: dict) -> tuple[str, dict]:
        return str(uuid5(NAMESPACE_OID, f"qianshu-report:{digest}:{suffix}")), card

    def _active(self, digest: str, now: float) -> bool:
        return self.window.contains(now) and (
            not digest.startswith(_MAIL_PREFIX)
            or (self.mail_stop is not None and not self.mail_stop.is_set())
        )

    def _binding(self, digest: str) -> str | None:
        return self.mail_binding if digest.startswith(_MAIL_PREFIX) else self.binding

    def _try_send(
        self, digest: str, payload: tuple[str, dict], first_attempt: float, *, notice: bool = False,
    ) -> bool:
        request_id, card = payload

        def check_attempt() -> None:
            now = self.clock()
            if not self._active(digest, now) or now - first_attempt > _REPORT_RETRY_SECONDS:
                raise RuntimeError("汇报自动发送期限已结束。")

        try:
            check_attempt()
            self.send(card, request_id, notice, check_attempt)
        except Exception:
            return False
        return True

    def _stop_stale(self, db: sqlite3.Connection, digest: str, report: sqlite3.Row) -> bool:
        now = self.clock()
        first_attempts = [report["page_first_attempt"]]
        if not report["notice_confirmed"]:
            first_attempts.append(report["notice_first_attempt"])
        if not any(attempt is not None and now - attempt > _REPORT_RETRY_SECONDS
                   for attempt in first_attempts):
            return False
        db.execute("""
            UPDATE reports SET manual_page = sent_pages + 1, pages = NULL, notice = NULL
            WHERE digest = ?
        """, (digest,))
        return True

    def _send_notice(self, digest: str) -> None:
        while self.window.contains(self.clock()):
            with self._write() as db:
                report = db.execute("""
                    SELECT notice, notice_confirmed, page_first_attempt, notice_first_attempt FROM reports
                    WHERE digest = ? AND binding = ? AND pages IS NOT NULL AND notice_confirmed = 0
                """, (digest, self.binding)).fetchone()
                if report is None or report["notice"] is None or self._stop_stale(db, digest, report):
                    return
                first_attempt = report["notice_first_attempt"]
                if first_attempt is None:
                    db.execute("UPDATE reports SET notice_first_attempt = ? WHERE digest = ?",
                               (self.clock(), digest))
                    continue
                confirmed = self._try_send(digest, json.loads(report["notice"]), first_attempt, notice=True)
                db.execute("""
                    UPDATE reports SET notice_confirmed = ?, stop_notice_failures = ? WHERE digest = ?
                """, (int(confirmed), int(not confirmed), digest))
                if not confirmed:
                    self._stop_stale(db, digest, report)
                return

    def _deliver(self, digest: str) -> None:
        while self._active(digest, self.clock()):
            with self._write() as db:
                report = db.execute("""
                    SELECT sent_pages, total_pages, pages, notice, notice_confirmed,
                           page_first_attempt, notice_first_attempt FROM reports
                    WHERE digest = ? AND binding = ? AND pages IS NOT NULL
                """, (digest, self._binding(digest))).fetchone()
                if report is None or self._stop_stale(db, digest, report):
                    return
                first_attempt = report["page_first_attempt"]
                if first_attempt is None:
                    # 提交首次尝试时刻，再进入持锁的发送阶段。进程退出后仍可核对期限。
                    db.execute("UPDATE reports SET page_first_attempt = ? WHERE digest = ?",
                               (self.clock(), digest))
                    continue
                number, total = report["sent_pages"] + 1, report["total_pages"]
                payload = json.loads(report["pages"])[number - 1]
                if self._try_send(digest, payload, first_attempt) or self._try_send(digest, payload, first_attempt):
                    db.execute("""
                        UPDATE reports SET sent_pages = ?, page_first_attempt = NULL,
                            pages = CASE WHEN total_pages = ? THEN NULL ELSE pages END,
                            notice = CASE WHEN total_pages = ? THEN NULL ELSE notice END
                        WHERE digest = ?
                    """, (number, number, number, digest))
                    continue
                if self._stop_stale(db, digest, report):
                    return
                if digest.startswith(_MAIL_PREFIX):
                    break
                prepare_notice = report["notice"] is None and self.window.contains(self.clock())
                if prepare_notice:
                    notice = self._payload(digest, "stopped", interrupted_report_card(number, total))
                    db.execute("UPDATE reports SET notice = ? WHERE digest = ?",
                               (json.dumps(notice, ensure_ascii=False), digest))
            # 中断卡也须先提交持久快照，才能发请求。
            if prepare_notice:
                self._send_notice(digest)
            break
        self.expire()

    def expire(self) -> None:
        with self._write() as db:
            db.execute("""
                UPDATE reports SET manual_page = sent_pages + 1, pages = NULL, notice = NULL
                WHERE pages IS NOT NULL AND expires_at <= ?
            """, (self.clock(),))

    def resume(
        self, *, mail_only: bool = False, managed: Callable[[str], bool] | None = None,
    ) -> None:
        self.expire()
        if not self.window.contains(self.clock()):
            return
        group_binding = None if mail_only else self.binding
        with closing(self._connect()) as db:
            pending = db.execute("""
                SELECT digest FROM reports WHERE binding IN (?, ?) AND pages IS NOT NULL ORDER BY rowid
            """, (group_binding, self.mail_binding)).fetchall()
        for report in pending:
            digest = report["digest"]
            is_mail = digest.startswith(_MAIL_PREFIX)
            if is_mail:
                self._deliver(digest)
            elif not mail_only and not (managed and managed(digest)):
                self._send_notice(digest)
                self._deliver(digest)

    def snapshot_status(self, digest: str) -> str | None:
        with closing(self._connect()) as db:
            row = db.execute("""
                SELECT binding, manual_page, sent_pages, total_pages, pages, notice,
                       page_first_attempt, notice_first_attempt, notice_confirmed
                FROM reports WHERE digest = ?
            """, (digest,)).fetchone()
        if row is None:
            return None
        if row["binding"] != self.binding or row["manual_page"] is not None:
            return "listed"
        if row["total_pages"] > 0 and row["sent_pages"] == row["total_pages"]:
            return "done"
        if not 0 <= row["sent_pages"] < row["total_pages"] or row["pages"] is None:
            return "manual_pending"
        attempts = [row["page_first_attempt"]]
        if not row["notice_confirmed"]:
            attempts.append(row["notice_first_attempt"])
        if any(t is not None and not 0 <= self.clock() - t <= _REPORT_RETRY_SECONDS for t in attempts):
            return "listed"
        pages = json.loads(row["pages"])
        if not isinstance(pages, list) or len(pages) != row["total_pages"]:
            return "manual_pending"
        payloads = list(enumerate(pages, 1))
        if row["notice"] is not None:
            payloads.append(("stopped", json.loads(row["notice"])))
        for suffix, payload in payloads:
            if not isinstance(payload, list) or len(payload) != 2 or not isinstance(payload[1], dict):
                return "manual_pending"
            if self._payload(digest, suffix, payload[1])[0] != payload[0]:
                return "manual_pending"
        return "report_saved"

    def recover_snapshot(self, digest: str) -> str | None:
        status = self.snapshot_status(digest)
        if status == "report_saved":
            self._send_notice(digest)
            self._deliver(digest)
            status = self.snapshot_status(digest)
            if status == "report_saved":
                return "manual_pending"
        return status

    def attach(self, entrance: Entrance, transport: Transport) -> None:
        # 旧快照没有入口阶段，沿用原续发路径。新版只在原认领锁下对账、续发。
        def managed(digest: str) -> bool:
            row = entrance.state.message_record(digest)
            return row is not None and row["stage"] is not None

        entrance.snapshot_status = self.snapshot_status
        entrance.recover_snapshot = self.recover_snapshot
        entrance.manual_send = self.send_manual
        entrance.transport = _EntranceTransport(transport, partial(self.resume, managed=managed))

    def send_manual(self, card: dict, digest: str, first: float) -> None:
        request_id, _ = self._payload(digest, "entrance-recovery", card)

        def check() -> None:
            now = self.clock()
            if not self.window.contains(now) or not first <= now < first + _REPORT_RETRY_SECONDS:
                raise RuntimeError("人工待办自动发送期限已结束。")

        check()
        self.send(card, request_id, True, check)

    def __call__(self, application: Application) -> Report:
        digest = sha256(application.message.message_id.encode()).hexdigest()
        self.store(digest, lambda: self.pipeline(application))
        return _REPORT_HANDLED

    def store(self, digest: str, build_pages: Callable[[], tuple[DetailPage, ...]]) -> None:
        with closing(self._connect()) as db:
            if db.execute("SELECT 1 FROM reports WHERE digest = ?", (digest,)).fetchone():
                return
        pages = [self._payload(digest, number, result_card(page))
                 for number, page in enumerate(build_pages(), 1)]
        if pages:
            with self._write() as db:
                inserted = db.execute("""
                    INSERT OR IGNORE INTO reports (digest, total_pages, binding, expires_at, pages)
                    VALUES (?, ?, ?, ?, ?)
                """, (digest, len(pages), self._binding(digest), self.window.end.timestamp(),
                      json.dumps(pages, ensure_ascii=False))).rowcount
            if inserted:
                self._deliver(digest)


def _processor(
    pipeline: Callable[[Application], tuple[DetailPage, ...]],
    send: _SendReport,
    window: Window,
    state_path: Path,
    *,
    scope: str = "",
    clock: Callable[[], float] = time.time,
    mail_stop: Event | None = None,
    mail_scope: str | None = None,
) -> _ReportProcessor:
    return _ReportProcessor(
        pipeline, send, window, state_path, scope=scope, clock=clock,
        mail_stop=mail_stop, mail_scope=mail_scope,
    )


class _OfflineTransport:
    def react(self, message_id: str) -> None:
        pass

    def reply(self, message_id: str, text: str, *, deadline: float) -> None:
        print(json.dumps({"notice": text}, ensure_ascii=False))

    def send_card(self, card: dict) -> str:
        print(json.dumps(card, ensure_ascii=False))
        return "offline"

    def send_report_card(
        self, card: dict, _request_id: str, _notice: bool, check_attempt: Callable[[], None],
    ) -> None:
        check_attempt()
        self.send_card(card)

    def history(self, start: float, end: float) -> tuple[Message, ...]:
        return ()

    def download(self, message_id: str, attachment: Attachment) -> bytes:
        raise RuntimeError("离线注入不提供附件。")


def _inject(
    args: argparse.Namespace, settings: Settings, window: Window, tag_dates: dict[str, date],
    sensitive_values: tuple[str, ...],
) -> None:
    fixture = _json(args.inject)
    raw = fixture["message"]
    message = Message(**{**raw, "bot_mention_keys": tuple(raw.get("bot_mention_keys", ()))})
    if not isinstance(message.content, str) or any(
        not isinstance(value, str) for value in message.bot_mention_keys
    ):
        raise ValueError("注入消息格式无效。")

    def model(*, system: str, user: str) -> str:
        return fixture["model_reply"]

    transport = _OfflineTransport()
    pipeline = Pipeline(
        model=model, tag_dates=tag_dates, sensitive_values=sensitive_values, companies_file=args.companies_file,
        legacy_companies=args.legacy_companies,
    )
    with tempfile.TemporaryDirectory(prefix="qianshu-inject-") as directory:
        state = State(Path(directory) / "state.sqlite", settings)
        try:
            processor = _processor(pipeline, transport.send_report_card, window, Path(directory) / "reports.sqlite")
            entrance = Entrance(
                settings, window, state, transport, processor,
            )
            try:
                processor.attach(entrance, transport)
                receipt = entrance.inject_message(message)
                if receipt is not None and (processing := receipt.result()) is not None:
                    processing.result()
            finally:
                entrance.close()
        finally:
            state.close()


def _load_mail_config(config: Config, env_file: Path) -> Config:
    try:
        with env_file.open(encoding="utf-8-sig") as stream:
            extra = dotenv_values(stream=stream, interpolate=False)
    except (OSError, UnicodeError):
        raise ConfigError(_MAIL_CONFIG_ERROR) from None
    values = {
        key: config[key]
        for key in ("MAIL_HOST", "MAIL_PORT", "MAIL_USER", "MAIL_PASSWORD", "MAIL_FOLDER")
        if key in config
    }
    for key in _MAIL_EXTRA:
        if (value := extra.get(key)) and value.strip():
            values[key] = value
    if any(key not in values for key in _MAIL_REQUIRED):
        raise ConfigError(_MAIL_CONFIG_ERROR)
    values.setdefault("MAIL_PORT", "993")
    return Config(values)


def _mail_summary(pages: tuple[DetailPage, ...], approved: bool) -> tuple[DetailPage, ...]:
    # 汇报只允许固定状态和计数。群卡片的字段、摘录和模型输出都留在内存中。
    status = "解析不完整，需人工确认。"
    if pages and len(pages[0].elements) > 1:
        heading = pages[0].elements[1].get("text", {}).get("content", "")
        if heading == "处理状态\n解析完成，校验执行异常。":
            status = "解析完成，校验执行异常。"
        elif heading == f"处理状态\n{EMPTY_DRAFTS_STATUS}":
            status = EMPTY_DRAFTS_STATUS
        elif count := re.fullmatch(r"处理状态\n解析完成，共 ([0-9]+) 条政策。", heading):
            total = int(count[1])
            validated = sum(
                bool(re.fullmatch(r"政策 [0-9]+ · 处理状态\n解析完成，待群卡片同意", text))
                for page in pages for element in page.elements
                if (text := element.get("text", {}).get("content", ""))
            )
            status = f"解析完成，共 {total} 条政策。通过校验 {validated} 条，需人工核对 {total - validated} 条。"
    return detail_pages("邮件", [
        CardLine("邮件审批", "已获审批" if approved else "不确定，交人工"),
        CardLine("处理状态", status),
    ])


@contextmanager
def _mail_worker(
    config: Config, window: Window, stop: Event, process: Callable[[str, bool, str], None],
    on_result: Callable[[mail.PollResult], None],
) -> Iterator[None]:
    end = window.end.timestamp()

    def wait(delay: float) -> bool:
        if stop.wait(min(delay, max(0, end - time.time()))):
            return True
        if not window.contains(time.time()):
            stop.set()
        return stop.is_set()

    def poll() -> None:
        while not wait(0):
            try:
                mail.run_polling(config, process, stop=stop, wait=wait, approval_judge=None, on_result=on_result)
            except Exception as error:
                _LOG.warning("mail_poll_failed count=1 category=%s", type(error).__name__)
                if wait(60):
                    return
            else:
                return

    worker = Thread(target=poll, name="mail-polling", daemon=True)
    deadline = Timer(max(0, end - time.time()), stop.set)
    deadline.daemon = True
    deadline.start()
    try:
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join(timeout=1)
    finally:
        deadline.cancel()


def _check_companies_file(path: Path) -> None:
    try:
        if not path.is_file():
            raise OSError
        path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ConfigError(_COMPANIES_FILE_ERROR) from None


@contextmanager
def _raw_output_directory(path: Path) -> Iterator[int]:
    check_output_path(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        raise ConfigError(_RAW_OUTPUT_DIR_ERROR) from None
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            raise ConfigError(_RAW_OUTPUT_DIR_ERROR)
        yield fd
    finally:
        os.close(fd)


def _save_raw_reply(path: Path, application: Application, reply: str) -> None:
    try:
        with _raw_output_directory(path) as directory:
            digest = fingerprint(application.text)
            timestamp = time.time_ns()
            while True:
                name = f"{timestamp}-{digest}.txt"
                check_output_path(path / name)
                try:
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                    break
                except FileExistsError:
                    timestamp += 1
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="") as output:
                    os.fchmod(output.fileno(), 0o600)
                    output.write(reply)
            except (OSError, UnicodeError):
                os.unlink(name, dir_fd=directory)
                raise
    except (ConfigError, OSError, UnicodeError):
        _LOG.warning("原始模型回复保存失败。")
        raise


def _serve(
    args: argparse.Namespace, settings: Settings, window: Window, tag_dates: dict[str, date],
    sensitive_values: tuple[str, ...], config: Config, *, mail_config: Config | None = None,
) -> None:
    model = configured_model(load_model_config(env_file=args.env_file, config=config))

    def complete(*, system: str, user: str) -> str:
        if not window.contains(time.time()):
            raise RuntimeError("验收窗口已关闭。")
        return model(system=system, user=user)

    pipeline = Pipeline(
        model=complete, tag_dates=tag_dates, sensitive_values=sensitive_values,
        companies_file=args.companies_file,
        legacy_companies=args.legacy_companies,
        on_reply=partial(_save_raw_reply, args.raw_output_dir) if args.raw_output_dir is not None else None,
    )

    def send(card: dict, request_id: str, _notice: bool, check_attempt: Callable[[], None]) -> None:
        _send_report_card(service.transport, card, request_id, check_attempt)

    if args.state.parent.stat().st_mode & 0o077:
        raise ValueError("汇报状态须保存在私有状态目录中。")
    report_state = args.state.with_name(f"{args.state.name}.report-pages.sqlite")
    scope = json.dumps([
        settings.app_id, settings.tenant_key, settings.chat_id, settings.bot_open_id,
        sorted(settings.allowed_senders), settings.approved_fingerprint,
    ])
    stop = Event() if mail_config is not None else None
    mail_scope = None
    if mail_config is not None:
        mail_scope = json.dumps([
            mail_config["MAIL_HOST"], mail_config["MAIL_USER"], mail_config.get("MAIL_FOLDER") or "INBOX",
            mail_config["MAIL_APPROVER"].strip().casefold(), mail_config["MAIL_TEST_MARKER"],
        ])
    processor = _processor(pipeline, send, window, report_state, scope=scope, mail_stop=stop, mail_scope=mail_scope)
    processor.expire()

    def log_unfinished() -> None:
        if args.state.exists():
            _LOG.warning("feishu_recovery_unfinished count=%d", len(State.recovery_list(args.state)))

    if not window.contains(time.time()):
        log_unfinished()
        raise ValueError("当前不在验收窗口内。")
    service = FeishuService(settings, window, args.state, processor)
    processor.attach(service.entrance, service.transport)

    def process_mail(body: str, approved: bool, fingerprint: str) -> None:
        digest = _MAIL_PREFIX + fingerprint

        def build_pages() -> tuple[DetailPage, ...]:
            now = time.time()
            if not processor._active(digest, now):
                raise RuntimeError("邮件验收窗口已关闭。")
            message = Message(fingerprint, settings.chat_id, "", int(now * 1000), "text", "")
            pages = _mail_summary(pipeline(Application(message, body, ())), approved)
            if not processor._active(digest, time.time()):
                raise RuntimeError("邮件验收窗口已关闭。")
            return pages

        processor.store(digest, build_pages)

    def resume_mail(_result: mail.PollResult) -> None:
        processor.resume(mail_only=True)

    polling = (
        _mail_worker(mail_config, window, stop, process_mail, resume_mail)
        if mail_config is not None and stop is not None else nullcontext()
    )
    try:
        with polling:
            service.run()
    finally:
        processor.expire()
        if time.time() >= window.end.timestamp():
            log_unfinished()


def _guardian_deploy(parser, args, chosen):
    """2c/2d 守望者受控入口。每次执行后读回并打印状态；不读任何业务凭据。"""
    others = (args.inject, args.handoff_only, args.mail, args.trial_switches, args.list_recovery,
              args.trial_publish_switches, args.trial_import_spend is not None, args.trial_reconcile,
              args.business_env_file, args.mingdao_config)
    if len(chosen) != 1 or any(others):
        parser.error("守望者命令须单独运行。")
    if args.trial_init_archive_ledger is not None:
        from .feishu import archive as A
        path = args.trial_init_archive_ledger
        if path.name != "archive-ledger.sqlite3" or args.state is not None or args.reason is not None:
            parser.error("初始化存档授权库须单独指定 私有目录/archive-ledger.sqlite3。")
        existed = path.exists() or path.is_symlink()
        try:
            if not existed:
                A.initialize_archive_ledger(path)
            with A._database(path) as db:
                columns = [row["name"] for row in db.execute("PRAGMA table_info(grants)")]
        except Exception:
            print("存档授权库初始化或读回失败，请核对私有目录。", file=sys.stderr)
            return 1
        result = "已存在，未覆盖" if existed else "已初始化"
        print(json.dumps({"path": str(path), "result": result, "exists": True, "grants_columns": columns},
                         ensure_ascii=False))
        return 0 if columns else 1
    if args.state is None or args.state.name != "trial-050.sqlite3":
        parser.error("守望者命令须指定 --state 私有目录/trial-050.sqlite3。")
    from .feishu.trial_approval import journal_at
    now = time.time()
    if args.trial_dedupe_request is not None or args.trial_dedupe_status is not None:
        from .feishu import trial_dedupe
        raw = args.trial_dedupe_request
        if raw is not None and (not args.reason or not args.reason.strip()):
            parser.error("查重请求须带 --reason。")
        if raw is None and args.reason is not None:
            parser.error("查重状态不接受 --reason。")
        try:
            with journal_at(args.state, readonly=raw is None) as j:
                if raw is None:
                    reg = int(args.trial_dedupe_status) if args.trial_dedupe_status else None
                    result = trial_dedupe.status(j.db, registration=reg)
                else:
                    result = trial_dedupe.request(j, int(raw[0]), int(raw[1]), raw[2], args.reason)
        except Exception:
            print("查重登记未确认，请核对私有登记库及开放移交。", file=sys.stderr)
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if args.trial_halt is not None:
        if (args.trial_halt == "status") != (args.reason is None) or (args.reason is not None and not args.reason.strip()):
            parser.error("停写位置位与清除须带 --reason；读回不带原因。")
        try:
            with journal_at(args.state) as j:
                if args.trial_halt != "status":
                    with j.db:
                        j.db.execute("BEGIN IMMEDIATE")
                        j.initialize()
                        if args.trial_halt == "set":
                            j.db.execute("INSERT OR IGNORE INTO trial_halt VALUES(1,?,?)", (args.reason, now))
                        else:
                            j.db.execute("DELETE FROM trial_halt WHERE id=1")
                        j.db.execute("INSERT INTO trial_guardian_log VALUES(?,?,?)",
                                     (now, "halt_" + args.trial_halt, args.reason))
                state = j.halt_state()
        except Exception:
            print("停写位读写失败，请核对私有登记库。", file=sys.stderr)
            return 1
        for key in ("halt_at",):
            if state[key] is not None:
                state[key] = datetime.fromtimestamp(state[key], timezone.utc).isoformat()
        if state["last_change"]:
            state["last_change"]["at"] = datetime.fromtimestamp(state["last_change"]["at"], timezone.utc).isoformat()
        print(json.dumps(state, ensure_ascii=False))
        return 0
    if args.trial_release_group is not None:
        return _release_group(parser, args, journal_at, now)
    from .feishu.trial_order import group_member, handoff_state, name_fingerprint, release_handoff
    raw = args.trial_release_handoff
    if args.reason is None or not args.reason.strip() or not all(x.isdecimal() for x in raw[:3]) \
            or not re.fullmatch(r"[0-9a-f]{16}", raw[3]):
        parser.error("销清移交须带 登记 版本 条目 政策名指纹 与 --reason。")
    reg, version, item = map(int, raw[:3])
    try:
        with journal_at(args.state) as j:
            keys = {r[0] for r in j.db.execute("""SELECT name_key FROM trial_handoff WHERE registration=?
                    AND version=? AND item=? AND cleared IS NULL""", (reg, version, item))}
            if len(keys) != 1 or name_fingerprint(next(iter(keys))) != raw[3]:
                print("登记 ID 或政策名指纹与登记库不符，未写入。", file=sys.stderr)
                return 1
            if group_member(j.db, reg, version, item) is not None:
                print("该条属同卡同名组，须用 --trial-release-group 按组销清，未写入。", file=sys.stderr)
                return 1
            print(json.dumps({"before": handoff_state(j.db, next(iter(keys)))}, ensure_ascii=False))
            with j.db:
                j.db.execute("BEGIN IMMEDIATE")
                release_handoff(j.db, reg, version, item, raw[3], args.reason, now)
            print(json.dumps({"after": handoff_state(j.db, next(iter(keys)))}, ensure_ascii=False))
    except Exception:
        print("销清移交失败，请核对私有登记库。", file=sys.stderr)
        return 1
    return 0


def _release_group(parser, args, journal_at, now):
    """守望者按组销清同卡同名组移交（G509 / G487）：只在产品负责人当场明确同意时执行。执行前回显、执行后读回，
    回显只含登记号、条目号与指纹，不含政策名原文；成员不全、去向缺失、指纹不符即拒绝、非 0 退出、零写入。"""
    from .feishu.trial_order import DISPOSITIONS, check_group, group_state, release_group
    raw, members = args.trial_release_group, args.member or []
    if (args.reason is None or not args.reason.strip() or not all(x.isdecimal() for x in raw)
            or not members or not all(m[0].isdecimal() and re.fullmatch(r"[0-9a-f]{16}", m[1]) for m in members)
            or len({m[0] for m in members}) != len(members)):
        parser.error("按组销清须带 登记 版本、组内每个成员各一条 --member 条目 政策名指纹 去向，以及 --reason。")
    if any(m[2] not in DISPOSITIONS for m in members):
        print("每个成员须给出去向（built 已建 / not_built 不建 / merged 合并），未写入。", file=sys.stderr)
        return 1
    reg, version = map(int, raw)
    chosen = {int(m[0]): (m[1], m[2]) for m in members}
    try:
        with journal_at(args.state) as j:
            try:
                check_group(j.db, reg, version, chosen)
            except Exception:
                print("登记 ID、组成员或政策名指纹与登记库不符，未写入。", file=sys.stderr)
                return 1
            print(json.dumps({"before": group_state(j.db, reg, version)}, ensure_ascii=False))
            with j.db:
                j.db.execute("BEGIN IMMEDIATE")
                release_group(j.db, reg, version, chosen, args.reason, now)
            print(json.dumps({"after": group_state(j.db, reg, version)}, ensure_ascii=False))
    except Exception:
        print("按组销清失败，请核对私有登记库。", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="常驻转交飞书群 @，或在登记的验收窗口内处理飞书群申请。",
        epilog="离线文件为 JSON，message 按飞书入口 Message 字段填写，content 为 JSON 字符串。"
               "model_reply 为合成模型回复字符串。",
    )
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="私有 .env 文件")
    parser.add_argument("--window-start", type=datetime.fromisoformat, help="验收窗口开始时刻（含时区）")
    parser.add_argument("--window-end", type=datetime.fromisoformat, help="验收窗口结束时刻（含时区）")
    parser.add_argument("--state", type=Path, help="私有目录内的常驻服务 SQLite 状态文件")
    parser.add_argument("--inject", type=Path, help="离线注入文件，卡片以 JSON 行输出")
    parser.add_argument("--mail", action="store_true", help="在验收窗口内启用只读邮件轮询")
    parser.add_argument("--tag-dates", type=Path, help="私有 JSON 对象，标签名称映射到已确认的结束日期")
    parser.add_argument("--companies-file", type=Path,
                        help="私有公司对照表 CSV 或 TSV 路径，默认 .private/companies.tsv。")
    parser.add_argument("--legacy-companies", action="store_true",
                        help="按无表头两列或三列 TSV 读取公司对照表，默认关闭。")
    parser.add_argument("--raw-output-dir", type=Path,
                        help="常驻服务保存原始模型回复的现有 0700 目录。Git 工作区内须使用忽略目录。")
    parser.add_argument("--handoff-only", action="store_true", help="只把飞书群 @ 转交守望者。")
    parser.add_argument("--business-env-file", type=Path, help="仅转交监听器用于出站比对的业务私有配置。")
    parser.add_argument("--mingdao-config", type=Path, help="仅转交监听器用于定位官方接口令牌键名的明道云 JSON 配置。")
    parser.add_argument("--list-recovery", action="store_true", help="只读列出私有入口库未完成事项，供守望者上报。")
    parser.add_argument("--trial-switches", type=Path, help="常驻转交服务的试运行私有开关文件")
    parser.add_argument("--trial-publish-switches", type=Path, help="在私有登记中发布经确认的本次试运行开关修订")
    parser.add_argument("--trial-import-spend", help="一次性登记已核定的开发期累计美元金额")
    parser.add_argument("--trial-reconcile", nargs=4, metavar=("SCOPE", "GEN", "VALIDITY", "NEXT"),
                        help="按已核准的代次与水位登记确认请求，由常驻收信服务复核")
    parser.add_argument("--retry-of", type=int, help="重新确认时指定上一条 Hold 请求编号")
    parser.add_argument("--trial-init-archive-ledger", type=Path, metavar="ARCHIVE_LEDGER",
                        help="守望者部署用：仅首次初始化存档授权库（已有库不覆盖），执行后读回库与表结构。")
    parser.add_argument("--trial-halt", choices=("status", "set", "clear"),
                        help="守望者用：读回 / 置位 / 清除建单停写位（置位与清除须带 --reason，写入登记库留痕），执行后读回。")
    parser.add_argument("--trial-release-handoff", nargs=4, metavar=("REGISTRATION", "VERSION", "ITEM", "NAME_FP"),
                        help="守望者用：销清某条的人工移交，机器人重新取得该政策的建单资格。"
                             "此命令只在产品负责人当场明确同意时由守望者执行。须带登记 ID 与政策名指纹，均对上才写。"
                             "只用于非组移交：同卡同名组的条目须用 --trial-release-group。")
    parser.add_argument("--trial-release-group", nargs=2, metavar=("REGISTRATION", "VERSION"),
                        help="守望者用：按组销清同卡同名组的人工移交（恢复清单 order_group_handoff）。"
                             "此命令只在产品负责人当场明确同意时由守望者执行。须带登记 ID，并为组内每个成员各给一条"
                             " --member；成员不全、去向缺失或指纹不符即拒绝、零写入。")
    parser.add_argument("--trial-dedupe-request", nargs=3, metavar=("REGISTRATION", "VERSION", "NAME_FP"),
                        help="守望者用：为开放移交登记官方只读查重请求，须带 --reason。")
    parser.add_argument("--trial-dedupe-status", nargs="?", const="", metavar="REGISTRATION",
                        help="守望者用：读取查重结论与本地台账状态，可按登记号筛选。"
                             "平台有同名含候选行归一后命中。精确名未命中（全半角 / 空白变体未覆盖，需人工比对）"
                             "须人工到明道云按归一名比对后再判定是否补建。查询异常或总数与续页标志均缺失时记查重失败。")
    parser.add_argument("--member", nargs=3, action="append", metavar=("ITEM", "NAME_FP", "DISPOSITION"),
                        help="按组销清的组成员：条目号、展示名指纹（恢复清单 members[].display_fp）与去向"
                             "（built 已建 / not_built 不建 / merged 合并）。")
    parser.add_argument("--reason", help="停写位置位 / 清除、销清移交或请求查重的原因（写入登记库）")
    parser.add_argument("--approval", type=Path,
                        help="060 主路档位私有文件（QIANSHU_APPROVAL_MODE 等）；与 --env-file、--mingdao-config "
                             "一起单独启动新主路常驻服务。--trial-switches 只用于核对 050 开关未开。")
    parser.add_argument("approval_command", nargs="?", choices=("delete-test",), metavar="delete-test",
                        help="守望者一次性命令（0.6.4.3）：与 --approval、--env-file、--mingdao-config 一起，"
                             "补删一张删除前置失败、删除请求从未发出的【测试】单；常驻主路在跑时拒绝。"
                             "只由守望者单次执行；并发执行无条件更新保护。0.7.0 起测试单由人工删除，本命令保留不用。")
    parser.add_argument("--id", type=int, help="delete-test 指定台账 send 行号；不给则取第一条可处理行。")
    args = parser.parse_args(argv)
    if (args.approval_command is not None or args.id is not None) and args.approval is None:
        parser.error("delete-test 与 --id 只与 --approval 一起使用。")
    if args.id is not None and args.approval_command is None:
        parser.error("--id 只与 delete-test 一起使用。")
    if args.approval is not None:
        others = (args.window_start, args.window_end, args.state, args.inject, args.mail, args.handoff_only,
                  args.list_recovery, args.trial_publish_switches, args.trial_import_spend, args.trial_reconcile,
                  args.business_env_file, args.raw_output_dir)
        if any(value not in (None, False) for value in others):
            parser.error("--approval 只与 --env-file、--mingdao-config、--companies-file、--trial-switches 一起使用。")
        if args.approval_command == "delete-test":
            from .approval.service import delete_test_main
            return delete_test_main(args)
        from .approval.service import main as approval_main
        return approval_main(args)
    deploy = [name for name in ("trial_init_archive_ledger", "trial_halt", "trial_release_handoff",
                                "trial_release_group", "trial_dedupe_request", "trial_dedupe_status")
              if getattr(args, name) is not None]
    if args.member and args.trial_release_group is None:
        parser.error("--member 只与 --trial-release-group 一起使用。")
    if deploy:
        if _guardian_environment_blocked():
            parser.error(_DEPLOY_HELP)
        return _guardian_deploy(parser, args, deploy)
    if (args.trial_reconcile or args.list_recovery) and _guardian_environment_blocked():
        parser.error(_GUARDIAN_HELP)
    if args.retry_of is not None and (not args.trial_reconcile or args.retry_of < 1):
        parser.error("--retry-of 需要确认命令及正整数编号。")
    if args.trial_publish_switches:
        if (args.state is None or args.state.name != "trial-050.sqlite3" or
                any((args.inject, args.handoff_only, args.mail, args.trial_switches, args.list_recovery,
                     args.trial_import_spend is not None, args.trial_reconcile))):
            parser.error("试运行开关发布须独立指定 --state 私有目录/trial-050.sqlite3。")
        from .feishu.trial_consumer import publish_switches
        try:
            publish_switches(args.trial_publish_switches, args.state)
        except Exception:
            print("试运行开关发布失败，请核对私有开关及登记库。", file=sys.stderr)
            return 1
        return 0
    if args.trial_import_spend is not None or args.trial_reconcile:
        if (args.state is None or args.state.name != "trial-050.sqlite3"
                or any((args.mail, args.handoff_only, args.trial_switches, args.inject, args.list_recovery))
                or (args.trial_import_spend is not None and args.trial_reconcile)):
            parser.error("费用导入及人工对账须独立指定 --state 私有目录/trial-050.sqlite3。")
        from .mail.trial_state import FormatHold, Store
        try:
            if args.trial_reconcile:
                check_output_path(args.state, git_env={"PATH": os.defpath})
                scope, *numbers = args.trial_reconcile
                with Store.confirmation_store(args.state) as store:
                    request = store.request_confirmation(scope, *map(int, numbers), retry_of=args.retry_of or 0)
                print(f"确认请求 {request}")
            else:
                check_output_path(args.state)
                store = Store(args.state)
                with closing(store.db):
                    store.import_spend(args.trial_import_spend)
        except FormatHold as exc:
            print(exc, file=sys.stderr)
            return 1
        except Exception:
            print("试运行私有登记失败，请核对金额、代次与已有登记。", file=sys.stderr)
            return 1
        return 0
    if args.trial_switches and not args.handoff_only:
        parser.error("--trial-switches 须与 --handoff-only 一起使用。")
    if args.list_recovery:
        if args.state is None or any((args.inject, args.handoff_only, args.mail)):
            parser.error("--list-recovery 需要 --state，并须独立于发送入口运行。")
        try:
            with State.recovery_connection(args.state) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "feishu_messages" in tables:
                    rows = State.unfinished_records(db)
                    label = f"未完成记录数 {len(rows)}"
                else:
                    # 试运行登记库同时承载收信确认与审批：确认请求在前（无 kind 字段），
                    # 审批恢复事项随后（各带 kind），守望者一次调用即可看全。
                    rows, counts = [], []
                    if {"mailbox", "registration"} <= tables:
                        from .mail.trial_state import Store
                        confirmations = Store.confirmation_list(args.state, db)
                        rows.extend(confirmations)
                        counts.append(f"确认请求数 {len(confirmations)}")
                        counts.append(f"段长度不符登记数 {Store.mismatch_count(db)}")
                    if "trial_card" in tables:
                        from .feishu.trial_approval import recovery
                        approvals = recovery(db)
                        rows.extend(approvals)
                        counts.append(f"审批恢复事项数 {len(approvals)}")
                    if not counts:
                        raise ValueError("无法识别登记库。")
                    label = "；".join(counts)
        except (OSError, ValueError, sqlite3.Error):
            print("恢复清单读取失败，请核对私有入口库。", file=sys.stderr)
            return 1
        print(json.dumps(rows, ensure_ascii=False))
        print(label, file=sys.stderr)
        return 0
    if args.handoff_only:
        if any((args.window_start, args.window_end, args.state, args.inject, args.mail,
                args.tag_dates, args.companies_file, args.legacy_companies, args.raw_output_dir)):
            parser.error("--handoff-only 只与 --env-file、--business-env-file、--mingdao-config 一起使用。")
        try:
            from .feishu.handoff import HandoffService, MentionLog

            if args.trial_switches:
                # Trace #221（0.6.0）：050 试运行路径（收信冻结、分拣、出卡、审批子进程）不再装配，代码删除留到 W5。
                print("050 试运行路径已停用，忽略 --trial-switches；060 主路用 --approval 单独启动。", file=sys.stderr)
            settings, path = load_handoff_settings(
                args.env_file, for_listener=True, business_env_file=args.business_env_file,
                mingdao_config=args.mingdao_config,
            )
            setup_logging({"FEISHU_APP_SECRET": settings.app_secret})
            with MentionLog.listening(path, settings) as store:
                result = HandoffService(store).run() or 0
            if result and __name__ == "__main__":
                os._exit(result)
            return result
        except ConfigError as error:
            print(error, file=sys.stderr)
            return 1
        except Exception:
            print("飞书 @ 转交服务启动或运行失败，请核对私有转交日志和长连接配置。", file=sys.stderr)
            return 1
        return 0
    if args.business_env_file is not None:
        parser.error("--business-env-file 仅用于 --handoff-only。")
    if args.mingdao_config is not None:
        parser.error("--mingdao-config 仅用于 --handoff-only。")
    if args.window_start is None or args.window_end is None:
        parser.error("群申请入口须指定 --window-start 和 --window-end。")
    if args.inject is None and args.state is None:
        parser.error("常驻服务须指定 --state。")
    if args.mail and args.inject is not None:
        parser.error("--mail 仅用于常驻服务。")
    if args.raw_output_dir is not None and args.inject is not None:
        parser.error("--raw-output-dir 仅用于常驻服务。")

    try:
        if args.inject is None:
            if args.companies_file is None:
                args.companies_file = DEFAULT_COMPANIES_FILE
            _check_companies_file(args.companies_file)
            if args.raw_output_dir is not None:
                with _raw_output_directory(args.raw_output_dir):
                    pass
        config = load_config(env_file=args.env_file)
        mail_config = _load_mail_config(config, args.env_file) if args.mail else None
        setup_logging(config if mail_config is None else {**config, **mail_config})
        settings = load_settings(args.env_file)
        window = Window(args.window_start, args.window_end)
        tag_dates = _tag_dates(args.tag_dates)
        sensitive_values = tuple(
            config[key] for key in ("FEISHU_APP_SECRET", "ANTHROPIC_API_KEY", "AI_BACKUP_API_KEY", "MINGDAO_PASSWORD",
                                    "MINGDAO_ACCOUNT", "MAIL_PASSWORD", "MAIL_USER") if key in config
        )
        if args.inject is not None:
            _inject(args, settings, window, tag_dates, sensitive_values)
        else:
            _serve(args, settings, window, tag_dates, sensitive_values, config, mail_config=mail_config)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception:
        print("群申请入口运行失败，请核对配置、验收窗口与输入。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
