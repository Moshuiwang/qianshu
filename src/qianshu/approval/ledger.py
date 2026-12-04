"""060 主路自己的 sqlite 台账（不复用 trial_state）。

单线程使用：同一时刻只有常驻服务的主路一个写入者；命令行清除停写位等操作也走同一文件，
靠 sqlite 自身锁串行。
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS folder_state (
    folder TEXT PRIMARY KEY, uidvalidity INTEGER NOT NULL, next_uid INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS header_index (
    folder TEXT NOT NULL, uid INTEGER NOT NULL, message_id TEXT, in_reply_to TEXT,
    sender TEXT NOT NULL, sent_at TEXT, PRIMARY KEY (folder, uid));
CREATE INDEX IF NOT EXISTS header_by_id ON header_index (folder, message_id);
CREATE TABLE IF NOT EXISTS reply_done (
    scope TEXT NOT NULL, reply_id TEXT NOT NULL, outcome TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (scope, reply_id));
CREATE TABLE IF NOT EXISTS application (
    scope TEXT NOT NULL, application_id TEXT NOT NULL, reply_id TEXT NOT NULL, at TEXT NOT NULL,
    authored TEXT NOT NULL DEFAULT '', finished INTEGER NOT NULL DEFAULT 0, planned TEXT,
    PRIMARY KEY (scope, application_id));
CREATE TABLE IF NOT EXISTS announced (
    scope TEXT NOT NULL, application_id TEXT NOT NULL, item TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (scope, application_id, item));
CREATE TABLE IF NOT EXISTS send (
    id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, application_id TEXT NOT NULL,
    item_key TEXT NOT NULL, name TEXT NOT NULL, test INTEGER NOT NULL, status TEXT NOT NULL,
    record_id TEXT, detail TEXT, at TEXT NOT NULL, updated_at TEXT NOT NULL,
    country TEXT, company TEXT, item_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS stop_write (
    id INTEGER PRIMARY KEY AUTOINCREMENT, set_at TEXT NOT NULL, reason TEXT NOT NULL,
    cleared_at TEXT, cleared_note TEXT);
CREATE TABLE IF NOT EXISTS parse_count (day TEXT PRIMARY KEY, count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS notice (key TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS read_health (
    id INTEGER PRIMARY KEY CHECK (id = 1), since TEXT NOT NULL, notified INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS test_quota_reset (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, note TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS replay_reply (
    reply_id TEXT PRIMARY KEY, outcome TEXT NOT NULL, application_id TEXT, sent_at TEXT, at TEXT NOT NULL,
    authored_json TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS replay_app (
    application_id TEXT PRIMARY KEY, reply_id TEXT NOT NULL, status TEXT NOT NULL,
    country TEXT, failure TEXT, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS replay_item (
    application_id TEXT NOT NULL, item_key TEXT NOT NULL, country TEXT, policy_type TEXT,
    benefit_type TEXT, buildable INTEGER NOT NULL, duplicate INTEGER NOT NULL, reason_code TEXT,
    reason TEXT, compared TEXT NOT NULL, company TEXT, category TEXT NOT NULL,
    tags_total INTEGER NOT NULL, tags_available INTEGER NOT NULL, tags_unknown INTEGER NOT NULL,
    name_checked INTEGER NOT NULL, name_match INTEGER NOT NULL, same_tag TEXT NOT NULL,
    parse_reasons TEXT NOT NULL DEFAULT '[]', mingdao_status TEXT NOT NULL DEFAULT 'not_run',
    mingdao_reason TEXT, reason_side TEXT, buildable_test INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (application_id, item_key));
CREATE TABLE IF NOT EXISTS not_built_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, reply_id TEXT, application_id TEXT,
    item TEXT NOT NULL, code TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS replay_reset (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, note TEXT NOT NULL);
"""


@dataclass(frozen=True)
class HeaderRow:
    folder: str
    uid: int
    message_id: str | None
    in_reply_to: str | None
    sender: str
    sent_at: datetime | None


def _iso(value: datetime) -> str:
    return value.isoformat()


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


# 表结构变了就升版本、换新路径，不做迁移（审核 #1）。5：replay_item 增加分层原因与测试档口径可建（0.6.3 F2、F3）；
# 旧版本台账拒绝启动，部署改用新台账路径，旧台账保留只读备查。
SCHEMA_VERSION = 5


class LedgerVersionError(RuntimeError):
    """台账版本不符：拒绝启动，绝不在旧表上运行。"""


def _open(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_WRONLY | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("台账须为普通文件。")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    connection = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = connection.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
        if tables == 0 and version == 0:
            # 全新空库：先写版本号再建表（建表幂等，中途中断下次照常补齐）。
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            version = SCHEMA_VERSION
        if version != SCHEMA_VERSION:
            raise LedgerVersionError("台账版本不符，请换新路径")
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(_SCHEMA)
    except BaseException:
        connection.close()
        raise
    return connection


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = _open(path)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # ---- 头部索引 ----
    def folder_state(self, folder: str) -> tuple[int, int] | None:
        row = self.db.execute("SELECT uidvalidity, next_uid FROM folder_state WHERE folder=?", (folder,)).fetchone()
        return (row[0], row[1]) if row else None

    def reset_folder(self, folder: str, uidvalidity: int) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM header_index WHERE folder=?", (folder,))
            db.execute("INSERT OR REPLACE INTO folder_state VALUES (?, ?, 1)", (folder, uidvalidity))

    def store_headers(self, folder: str, uidvalidity: int, rows: list[HeaderRow], next_uid: int) -> None:
        with self.tx() as db:
            db.executemany(
                "INSERT OR REPLACE INTO header_index VALUES (?, ?, ?, ?, ?, ?)",
                [(folder, r.uid, r.message_id, r.in_reply_to, r.sender,
                  _iso(r.sent_at) if r.sent_at else None) for r in rows])
            db.execute("INSERT OR REPLACE INTO folder_state VALUES (?, ?, ?)", (folder, uidvalidity, next_uid))

    def _row(self, row: sqlite3.Row) -> HeaderRow:
        return HeaderRow(row["folder"], row["uid"], row["message_id"], row["in_reply_to"],
                         row["sender"], _parse(row["sent_at"]))

    def find(self, folder: str, message_id: str) -> HeaderRow | None:
        row = self.db.execute(
            "SELECT * FROM header_index WHERE folder=? AND message_id=? ORDER BY uid DESC LIMIT 1",
            (folder, message_id)).fetchone()
        return self._row(row) if row else None

    def has_sender(self, folder: str) -> bool:
        """该文件夹索引里是否至少有一行解析出了发件人。"""
        return self.db.execute("SELECT 1 FROM header_index WHERE folder=? AND sender<>'' LIMIT 1",
                               (folder,)).fetchone() is not None

    def header_count(self, folder: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM header_index WHERE folder=?", (folder,)).fetchone()[0]

    def headers(self, folder: str) -> list[HeaderRow]:
        return [self._row(row) for row in self.db.execute(
            "SELECT * FROM header_index WHERE folder=? ORDER BY uid", (folder,))]

    def sent_copies(self) -> dict[str, int]:
        """「已发送」里同一 Message-ID 的份数（只列多于 1 份的）。"""
        return {row[0]: row[1] for row in self.db.execute(
            "SELECT message_id, COUNT(*) FROM header_index WHERE folder='sent' AND message_id IS NOT NULL "
            "GROUP BY message_id HAVING COUNT(*) > 1")}

    # ---- 回复与申请 ----
    def reply_done(self, scope: str, reply_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM reply_done WHERE scope=? AND reply_id=?",
                               (scope, reply_id)).fetchone() is not None

    def mark_reply(self, scope: str, reply_id: str, outcome: str, now: datetime) -> None:
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO reply_done VALUES (?, ?, ?, ?)", (scope, reply_id, outcome, _iso(now)))

    def application_claimed(self, scope: str, application_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM application WHERE scope=? AND application_id=?",
                               (scope, application_id)).fetchone() is not None

    def claim_application(self, scope: str, application_id: str, reply_id: str, now: datetime,
                          authored: str = "") -> None:
        """同一事务内：占用申请、标记回复已处理、当日解析计数 +1。之后崩溃也不会重解析或重建。"""
        with self.tx() as db:
            db.execute("INSERT INTO application (scope, application_id, reply_id, at, authored) VALUES (?, ?, ?, ?, ?)",
                       (scope, application_id, reply_id, _iso(now), authored))
            db.execute("INSERT OR IGNORE INTO reply_done VALUES (?, ?, 'claimed', ?)", (scope, reply_id, _iso(now)))
            day = now.date().isoformat()
            db.execute("INSERT INTO parse_count VALUES (?, 1) ON CONFLICT(day) DO UPDATE SET count=count+1", (day,))

    def finish_application(self, scope: str, application_id: str) -> None:
        with self.tx() as db:
            db.execute("UPDATE application SET finished=1 WHERE scope=? AND application_id=?", (scope, application_id))

    def set_planned(self, scope: str, application_id: str, names: list[str]) -> None:
        """登记本批全部条目名（第三轮 E 项）：收尾时逐条看是否已有发送记录或已公告。"""
        with self.tx() as db:
            db.execute("UPDATE application SET planned=? WHERE scope=? AND application_id=?",
                       (json.dumps(names, ensure_ascii=False), scope, application_id))

    def planned(self, scope: str, application_id: str) -> list[str] | None:
        row = self.application_row(scope, application_id)
        return None if row is None or row["planned"] is None else json.loads(row["planned"])

    def announce(self, scope: str, application_id: str, names: list[str], at: datetime) -> None:
        with self.tx() as db:
            db.executemany("INSERT OR IGNORE INTO announced (scope, application_id, item, at) VALUES (?, ?, ?, ?)",
                           [(scope, application_id, name, _iso(at)) for name in names])

    def announced(self, scope: str, application_id: str) -> set[str]:
        return {row[0] for row in self.db.execute(
            "SELECT item FROM announced WHERE scope=? AND application_id=?", (scope, application_id))}

    def unfinished_applications(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM application WHERE finished=0 ORDER BY at"))

    def application_row(self, scope: str, application_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM application WHERE scope=? AND application_id=?",
                               (scope, application_id)).fetchone()

    def count(self, folder: str, message_id: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM header_index WHERE folder=? AND message_id=?",
                               (folder, message_id)).fetchone()[0]

    def log_not_built(self, reply_id: str | None, application_id: str | None,
                      reasons: list[tuple[str, str, str]], now: datetime) -> None:
        """0.6.4（G684）：每条不建原因留台账（条目名, 原因码, 原因文字）。新表幂等建立，旧台账无需迁移。"""
        with self.tx() as db:
            db.executemany("INSERT INTO not_built_log (at, reply_id, application_id, item, code, reason) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           [(_iso(now), reply_id, application_id, item, code, reason) for item, code, reason in reasons])

    def not_built_log(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM not_built_log ORDER BY id"))

    def count_parse(self, now: datetime) -> None:
        """模型补全调用计入当日解析上限（0.6.4，G673）。"""
        with self.tx() as db:
            day = now.date().isoformat()
            db.execute("INSERT INTO parse_count VALUES (?, 1) ON CONFLICT(day) DO UPDATE SET count=count+1", (day,))

    def parses_on(self, day: str) -> int:
        row = self.db.execute("SELECT count FROM parse_count WHERE day=?", (day,)).fetchone()
        return row[0] if row else 0

    # ---- 建单记录 ----
    def register_send(self, scope: str, application_id: str, item_key: str, name: str, test: bool,
                      now: datetime, *, country: str | None = None, company: str | None = None,
                      item_json: str = "{}") -> int:
        """create 之前持久登记「已发送」，连同重启后回读要用的条目信息。"""
        with self.tx() as db:
            cursor = db.execute(
                "INSERT INTO send (scope, application_id, item_key, name, test, status, at, updated_at, "
                "country, company, item_json) VALUES (?, ?, ?, ?, ?, 'sent', ?, ?, ?, ?, ?)",
                (scope, application_id, item_key, name, int(test), _iso(now), _iso(now), country, company, item_json))
            return cursor.lastrowid

    def update_send(self, send_id: int, status: str, now: datetime, *, record_id: str | None = None,
                    detail: str | None = None) -> None:
        with self.tx() as db:
            db.execute("UPDATE send SET status=?, record_id=COALESCE(?, record_id), detail=?, updated_at=? WHERE id=?",
                       (status, record_id, detail, _iso(now), send_id))

    def sends(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM send ORDER BY id"))

    def test_sends_since_reset(self) -> int:
        reset = self.db.execute("SELECT MAX(at) FROM test_quota_reset").fetchone()[0]
        query = "SELECT COUNT(*) FROM send WHERE test=1"
        if reset:
            return self.db.execute(query + " AND at > ?", (reset,)).fetchone()[0]
        return self.db.execute(query).fetchone()[0]

    def reset_test_quota(self, note: str, now: datetime) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO test_quota_reset (at, note) VALUES (?, ?)", (_iso(now), note))

    # ---- 停写位 ----
    def stop_active(self) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM stop_write WHERE cleared_at IS NULL ORDER BY id LIMIT 1").fetchone()

    def set_stop(self, reason: str, now: datetime) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO stop_write (set_at, reason) VALUES (?, ?)", (_iso(now), reason))

    def clear_stop(self, note: str, now: datetime) -> int:
        """守望者核实后清除；返回清除的停写记录数，并记录清除时刻与说明。"""
        with self.tx() as db:
            return db.execute("UPDATE stop_write SET cleared_at=?, cleared_note=? WHERE cleared_at IS NULL",
                              (_iso(now), note)).rowcount

    def stop_history(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM stop_write ORDER BY id"))

    # ---- 一次性提示 ----
    def notice_once(self, key: str, now: datetime) -> bool:
        with self.tx() as db:
            return db.execute("INSERT OR IGNORE INTO notice VALUES (?, ?)", (key, _iso(now))).rowcount == 1

    def clear_notice(self, key: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM notice WHERE key=?", (key,))

    def has_notice(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM notice WHERE key=?", (key,)).fetchone() is not None

    # ---- 读失败 ----
    def read_failed(self, now: datetime) -> tuple[datetime, bool]:
        with self.tx() as db:
            db.execute("INSERT OR IGNORE INTO read_health VALUES (1, ?, 0)", (_iso(now),))
            row = db.execute("SELECT since, notified FROM read_health WHERE id=1").fetchone()
        return datetime.fromisoformat(row[0]), bool(row[1])

    def mark_read_notified(self) -> None:
        with self.tx() as db:
            db.execute("UPDATE read_health SET notified=1 WHERE id=1")

    def read_ok(self) -> tuple[datetime, bool] | None:
        with self.tx() as db:
            row = db.execute("SELECT since, notified FROM read_health WHERE id=1").fetchone()
            db.execute("DELETE FROM read_health")
        return (datetime.fromisoformat(row[0]), bool(row[1])) if row else None

    # ---- 演练回放 ----
    def replay_reply(self, reply_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM replay_reply WHERE reply_id=?", (reply_id,)).fetchone()

    def mark_replay_reply(self, reply_id: str, outcome: str, application_id: str | None,
                          sent_at: datetime | None, now: datetime, authored: tuple[str, ...] = ()) -> None:
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO replay_reply VALUES (?, ?, ?, ?, ?, ?)",
                       (reply_id, outcome, application_id, _iso(sent_at) if sent_at else None, _iso(now),
                        json.dumps(list(authored), ensure_ascii=False)))

    def replay_replies(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM replay_reply ORDER BY reply_id"))

    def replay_app(self, application_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM replay_app WHERE application_id=?", (application_id,)).fetchone()

    def claim_replay(self, application_id: str, reply_id: str, now: datetime) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO replay_app VALUES (?, ?, 'claimed', NULL, NULL, ?)",
                       (application_id, reply_id, _iso(now)))

    def replay_parsed(self) -> int:
        """计入回放上限的申请数：读不出、带附件、切不准等未调用解析的不计。"""
        return self.db.execute(
            "SELECT COUNT(*) FROM replay_app WHERE status NOT IN "
            "('unreadable', 'attachments', 'no_separation', 'no_body', 'no_reply_time')").fetchone()[0]

    def finish_replay(self, application_id: str, status: str, country: str | None, failure: str | None,
                      items: list[tuple]) -> None:
        with self.tx() as db:
            db.execute("UPDATE replay_app SET status=?, country=?, failure=? WHERE application_id=?",
                       (status, country, failure, application_id))
            db.executemany("INSERT OR REPLACE INTO replay_item VALUES "
                           "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           [(application_id, *item) for item in items])

    def replay_apps(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM replay_app ORDER BY application_id"))

    def replay_items(self) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM replay_item ORDER BY application_id, item_key"))

    def reset_replay(self, note: str, now: datetime) -> None:
        """守望者重开一轮回放：清空回放进度与汇总已发标记，记录时刻。"""
        with self.tx() as db:
            for table in ("replay_reply", "replay_app", "replay_item"):
                db.execute(f"DELETE FROM {table}")
            db.execute("DELETE FROM notice WHERE key='drill-summary'")
            db.execute("INSERT INTO replay_reset (at, note) VALUES (?, ?)", (_iso(now), note))
