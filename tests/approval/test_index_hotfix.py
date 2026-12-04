"""0.6.1 热修（Trace #221，G640 / G655）：建索引按现有 UID 分批、台账自愈、每轮计数日志、停机信号。全部为合成数据。"""

from __future__ import annotations

import logging
import math
import os
import random
import signal
from datetime import timedelta
from threading import Event

import pytest

from approval_fakes import APPLICANT, OWNER, T0, World, raw_headers
from qianshu.approval.ports import MailboxRebuilt

BASE = 1_651_540_000
BATCH = 128
CALL_BUDGET = 50  # 超出即判「仍按 UID 区间空扫」，基线上快速失败而不是空转数小时


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _sparse(world, folder="inbox", count=300, start=BASE, seed=7):
    rng = random.Random(seed)
    box = world.mail.folders[folder]
    uid = start
    uids = []
    for n in range(count):
        uid += rng.choice((1, 2, 3, 17, 250, 4_000, 91_237))
        box.messages[uid] = (raw_headers(f"<s{folder}{n}@example.org>", APPLICANT, T0 - timedelta(hours=n)), (),
                             f"<s{folder}{n}@example.org>")
        uids.append(uid)
    return uids


def _budget(world):
    original = world.mail.headers
    calls = []

    def headers(folder, first, last):
        calls.append((folder, first, last))
        if len(calls) > CALL_BUDGET:
            raise AssertionError("头部请求次数超出预算：仍在按 UID 区间空扫")
        return original(folder, first, last)

    world.mail.headers = headers
    return calls


def _sync(world, batch=BATCH, events=None):
    from qianshu.approval.mailbox import sync_index
    return sync_index(world.mail, world.ledger, (events if events is not None else []).append, batch=batch)


def test_sparse_ten_digit_uids_index_in_one_round(world):
    uids = _sparse(world)
    calls = _budget(world)
    _sync(world)
    assert [r.uid for r in world.ledger.headers("inbox")] == uids
    assert world.mail.uid_calls == 1  # 「已发送」为空不列；收件箱列 1 次
    assert len(calls) == math.ceil(len(uids) / BATCH)
    assert world.ledger.folder_state("inbox")[1] == uids[-1] + 1


def test_incremental_reads_only_new_mail(world):
    uids = _sparse(world)
    calls = _budget(world)
    _sync(world)
    del calls[:]
    before = world.mail.uid_calls
    new = [uids[-1] + 5, uids[-1] + 90_000]
    for n, uid in enumerate(new):
        world.mail.folders["inbox"].messages[uid] = (raw_headers(f"<new{n}@example.org>", APPLICANT, T0), (),
                                                     f"<new{n}@example.org>")
    _sync(world)
    assert world.mail.uid_calls == before + 1
    assert calls == [("inbox", new[0], new[1])]
    assert len(world.ledger.headers("inbox")) == len(uids) + 2
    _sync(world)  # 再无新信：不列也不取头部
    assert world.mail.uid_calls == before + 1 and len(calls) == 1


def test_stuck_060_ledger_heals_and_finds_old_mail(world):
    # 0.6.0 卡住留下的状态：folder_state 已推进到 200000，header_index 为空。
    world.ledger.store_headers("inbox", 7, [], 200_000)
    world.ledger.store_headers("sent", 7, [], 200_000)
    uids = _sparse(world)
    world.mail.reply("<rep@example.com>", "<sinbox0@example.org>")  # 「已发送」UID 1，小于旧水位
    calls = _budget(world)
    _sync(world)
    assert [r.uid for r in world.ledger.headers("inbox")] == uids
    assert [r.message_id for r in world.ledger.headers("sent")] == ["<rep@example.com>"]
    assert len(calls) == math.ceil(len(uids) / BATCH) + 1


def test_uidvalidity_change_rebuilds_from_listing(world):
    uids = _sparse(world)
    events = []
    calls = _budget(world)
    _sync(world, events=events)
    world.mail.folders["inbox"].uidvalidity = 99
    del calls[:]
    before = world.mail.uid_calls
    _sync(world, events=events)
    assert [e.folder for e in events if isinstance(e, MailboxRebuilt)] == ["收件箱"]
    assert world.mail.uid_calls == before + 1
    assert len(calls) == math.ceil(len(uids) / BATCH)
    rows = world.ledger.headers("inbox")
    assert [r.uid for r in rows] == uids
    assert world.ledger.folder_state("inbox") == (99, uids[-1] + 1)
    _sync(world, events=events)
    assert len([e for e in events if isinstance(e, MailboxRebuilt)]) == 1


def _round_lines(caplog):
    return [r for r in caplog.records if r.name == "qianshu.approval.flow" and r.getMessage().startswith("approval_round ")]


@pytest.mark.parametrize("mode", ["dryrun", "live"])
def test_round_info_line_counts_only(tmp_path, caplog, mode):
    world = World(tmp_path, mode=mode, live_since=None if mode == "dryrun" else T0 - timedelta(days=1))
    world.mail.application("<app1@example.org>", "申请正文：合成政策一条")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>", when=T0 - timedelta(hours=1)
                     if mode == "dryrun" else T0)
    caplog.set_level(logging.INFO, logger="qianshu.approval.flow")
    world.run()
    [record] = _round_lines(caplog)
    assert record.levelno == logging.INFO
    text = record.getMessage()
    fields = dict(part.split("=", 1) for part in text.split()[1:])
    assert fields["mode"] == mode
    assert fields["sent_total"] == "1" and fields["sent_new"] == "1"
    assert fields["inbox_total"] == "1" and fields["inbox_new"] == "1"
    assert fields["approved"] == "1"
    assert fields["replayed"] == ("1" if mode == "dryrun" else "0") and fields["replay_limit"] == "100"
    assert fields["not_built"].isdigit() and fields["read_ok"] == "1"
    assert int(fields["imap_commands"]) >= 4
    assert float(fields["elapsed_s"]) >= 0
    for secret in ("@", "example", OWNER, APPLICANT, "同意", "申请正文", "合成"):
        assert secret not in text
    caplog.clear()
    world.run()  # 第二轮：无新信
    fields = dict(part.split("=", 1) for part in _round_lines(caplog)[0].getMessage().split()[1:])
    assert fields["sent_new"] == "0" and fields["inbox_new"] == "0" and fields["approved"] == "0"


def test_round_info_line_on_read_failure(world, caplog):
    world.mail.fail = True
    caplog.set_level(logging.INFO, logger="qianshu.approval.flow")
    world.run()
    [record] = _round_lines(caplog)
    assert "read_ok=0" in record.getMessage()


def test_info_line_reaches_project_log_file(tmp_path, monkeypatch):
    """setup_logging 下 INFO 落到日志文件（只读核对，不改全局日志行为）。"""
    from qianshu.logs import setup_logging
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    path = tmp_path / "log.jsonl"
    monkeypatch.setenv("QIANSHU_LOG_FILE", str(path))
    try:
        setup_logging({})
        logging.getLogger("qianshu.approval.flow").info("approval_round mode=%s", "dryrun")
        for handler in root.handlers:
            handler.flush()
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
    assert "approval_round mode=dryrun" in path.read_text(encoding="utf-8")


# ---------- 停机信号（G655 第 6 条） ----------

@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_stop_signal_exits_after_current_round(signum):
    from qianshu.approval import service as S

    stop = Event()
    rounds = []

    class _Engine:
        def run_once(self):
            rounds.append("start")
            os.kill(os.getpid(), signum)  # 轮中途收到信号：不中断本轮
            rounds.append("end")

    before = signal.getsignal(signum)
    restore = S.install_stop_signals(stop)
    try:
        S.run_forever(_Engine(), stop, interval=3600)
    finally:
        restore()
    assert rounds == ["start", "end"] and stop.is_set()
    assert signal.getsignal(signum) == before


# ---------- IMAP：只读列 UID ----------

class _Conn:
    def __init__(self, data, status="OK"):
        self.data, self.status, self.calls = data, status, []

    def uid(self, *args):
        self.calls.append(args)
        return self.status, self.data


def test_uid_list_is_single_readonly_fetch_and_counts_commands():
    from qianshu.mail.imap import ReadOnlyMailbox
    conn = _Conn([b"1 (UID 1651540007)", b"2 (UID 1651540003)", b"3 (FLAGS (\\Seen) UID 1651599999)", None])
    box = ReadOnlyMailbox(conn)
    assert box.uid_list(1651540000) == (1651540003, 1651540007, 1651599999)
    assert conn.calls == [("FETCH", "1651540000:*", "(UID)")]
    assert box.imap_commands == 1


def test_uid_list_filters_star_quirk_below_first():
    from qianshu.mail.imap import ReadOnlyMailbox
    # first 大于最大 UID 时，`first:*` 会回最后一封；不得算作新信。
    assert ReadOnlyMailbox(_Conn([b"300 (UID 1651540007)"])).uid_list(1651540008) == ()


@pytest.mark.parametrize("data", [[b"garbage"], [b"1 (FLAGS (\\Seen))"], [(b"1 (UID 5 {1}", b"x")],
                                  [b"1 (UID 5 UID 6)"], [b"1 (UID 99999999999)"]])
def test_uid_list_rejects_bad_shapes(data):
    from qianshu.mail.imap import MailError, ReadOnlyMailbox
    with pytest.raises(MailError):
        ReadOnlyMailbox(_Conn(data)).uid_list(1)


def test_uid_list_server_refusal_is_unavailable():
    from qianshu.mail.imap import MailUnavailable, ReadOnlyMailbox
    with pytest.raises(MailUnavailable):
        ReadOnlyMailbox(_Conn([b"x"], status="NO")).uid_list(1)


def test_imap_reader_skips_listing_when_nothing_new():
    from qianshu.approval.mailbox import ImapMailReader

    class _Box:
        commands = 0

        def __init__(self, exists, uidnext):
            self.state, self.listed = (7, uidnext, exists), []

        def sent_folder(self, config):
            return "Sent"

        def examine_snapshot(self, folder):
            return self.state

        def uid_list(self, first):
            self.listed.append(first)
            return (first, first + 9)

    empty = _Box(0, 1)
    assert ImapMailReader(empty, {}).uids("inbox", 1) == [] and empty.listed == []
    caught_up = _Box(5, 1651540010)
    assert ImapMailReader(caught_up, {}).uids("inbox", 1651540010) == [] and caught_up.listed == []
    fresh = _Box(5, 1651540010)
    assert ImapMailReader(fresh, {}).uids("inbox", 1) == [1, 10] and fresh.listed == [1]
