"""0.6.2 热修（Trace #221，G640 / G659）：163 怪癖下索引取完整头部、静默失败检测、发件人计数日志、演练汇总作废说明。
全部为合成数据。"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest

from approval_fakes import APPLICANT, OTHER, OWNER, T0, QuirkImap, World, quirk_reader, raw_headers
from qianshu.approval import Engine
from qianshu.approval.mailbox import ImapMailReader, sync_index
from qianshu.mail.imap import MailError, ReadOnlyMailbox


def _fill(world, owner=5, other=2, applications=8):
    for n in range(applications):
        world.mail.application(f"<app{n}@example.org>", when=T0 - timedelta(days=2, hours=n))
    for n in range(owner):
        world.mail.reply(f"<rep{n}@example.com>", f"<app{n}@example.org>", when=T0 - timedelta(days=1, hours=n))
    for n in range(other):
        world.mail.reply(f"<oth{n}@example.com>", f"<app{n}@example.org>", sender=OTHER,
                         when=T0 - timedelta(days=1, hours=n))


def _engine(world, conn):
    return Engine(world.settings, world.ledger, open_mail=quirk_reader(world.mail, conn), parser=world.parser,
                  mingdao=world.mingdao, archive=world.archive, reporter=world.reporter, now=world.clock)


def _candidates(world):
    owner = OWNER.casefold()
    return [r for r in world.ledger.headers("sent") if r.sender == owner and r.message_id and r.sent_at is not None]


def test_quirk_server_index_has_sender_and_date(tmp_path):
    world = World(tmp_path)
    _fill(world)
    conn = QuirkImap(world.mail)
    reader = ImapMailReader(ReadOnlyMailbox(conn), {})
    sync_index(reader, world.ledger, [].append)
    for folder in ("sent", "inbox"):
        rows = world.ledger.headers(folder)
        assert rows and all(r.sender and r.sent_at is not None and r.message_id for r in rows)
    assert len(_candidates(world)) == 5
    index_queries = [q for q in conn.queries if q != "(UID)"]
    assert index_queries and set(index_queries) == {"(UID BODY.PEEK[HEADER])"}


def test_quirk_fields_shape_is_what_broke_061():
    """替身自检：HEADER.FIELDS 怪癖形状下 sender / sent_at 确实解析为空（喂应判红的输入）。"""
    from approval_fakes import quirk_fields
    from qianshu.mail.message import headers, sender, sent_at
    parsed = headers(quirk_fields(raw_headers("<a@example.com>", OWNER, T0)))
    assert sender(parsed) == "" and sent_at(parsed) is None


def test_index_range_fetch_only_allows_peek_header():
    mailbox = ReadOnlyMailbox(object())
    for query in ("(UID BODY[HEADER])", "(UID BODY.PEEK[TEXT])", "(UID FLAGS)", "(BODY.PEEK[HEADER])"):
        with pytest.raises(MailError):
            mailbox._read_uid("FETCH", "1:5", query)
    with pytest.raises(MailError):
        mailbox._read_uid("FETCH", "5:1", "(UID BODY.PEEK[HEADER])")


def test_legacy_blank_sender_index_rebuilt_once(tmp_path):
    """台账自愈（第 4 项）：0.6.1 台账里某文件夹 sender 全空 → 该文件夹从头重建一次。"""
    world = World(tmp_path)
    _fill(world)
    sync_index(ImapMailReader(ReadOnlyMailbox(QuirkImap(world.mail, full_header_broken=True)), {}),
               world.ledger, [].append)
    assert world.ledger.header_count("sent") == 7 and not _candidates(world)
    sync_index(ImapMailReader(ReadOnlyMailbox(QuirkImap(world.mail)), {}), world.ledger, [].append)
    assert len(_candidates(world)) == 5
    assert all(r.sender for r in world.ledger.headers("inbox"))


def _round(caplog):
    lines = [r.getMessage() for r in caplog.records
             if r.name == "qianshu.approval.flow" and r.getMessage().startswith("approval_round ")]
    return dict(part.split("=", 1) for part in lines[-1].split()[1:])


def test_blank_sender_majority_blocks_round_and_rereads(tmp_path, caplog):
    from qianshu.approval.ports import SenderParseFailing
    world = World(tmp_path, mode="dryrun", live_since=None)
    _fill(world)
    caplog.set_level(logging.INFO, logger="qianshu.approval.flow")
    _engine(world, QuirkImap(world.mail, full_header_broken=True)).run_once()
    fields = _round(caplog)
    assert fields["read_ok"] == "0"
    assert fields["sent_sender_parsed"] == "0" and fields["inbox_sender_parsed"] == "0"
    [alert] = world.reporter.of(SenderParseFailing)
    assert (alert.parsed, alert.total) == (0, 15)
    assert not (world.tmp / "drill" / "summary.json").exists()
    assert len(world.ledger.replay_replies()) == 0
    assert world.ledger.header_count("sent") == 0 and world.ledger.header_count("inbox") == 0
    # 同样的坏响应再来一轮：不重复告警
    _engine(world, QuirkImap(world.mail, full_header_broken=True)).run_once()
    assert len(world.reporter.of(SenderParseFailing)) == 1
    # 修好后下一轮重读：发件人齐全，演练照常回放
    caplog.clear()
    _engine(world, QuirkImap(world.mail)).run_once()
    fields = _round(caplog)
    assert fields["read_ok"] == "1" and fields["sent_sender_parsed"] == "7" and fields["inbox_sender_parsed"] == "8"
    assert len(_candidates(world)) == 5
    summary = json.loads((world.tmp / "drill" / "summary.json").read_text())
    assert summary["replies"]["logical"] == 5


def test_small_blank_sample_does_not_alert(tmp_path):
    from qianshu.approval.ports import SenderParseFailing
    world = World(tmp_path, mode="dryrun", live_since=None)
    _fill(world, owner=3, other=0, applications=6)  # 9 封 < 10
    _engine(world, QuirkImap(world.mail, full_header_broken=True)).run_once()
    assert world.reporter.of(SenderParseFailing) == []


def test_half_blank_is_not_majority(tmp_path):
    """恰好一半为空不算「超过 50%」。"""
    from qianshu.approval.ports import SenderParseFailing
    world = World(tmp_path, mode="dryrun", live_since=None)
    for n in range(5):
        world.mail.application(f"<app{n}@example.org>", when=T0 - timedelta(days=2))
    box = world.mail.folders["inbox"]
    for n in range(5):
        uid = box.uidnext
        box.messages[uid] = (f"Message-ID: <bad{n}@example.org>\r\n\r\n".encode(), (), f"<bad{n}@example.org>")
    _engine(world, QuirkImap(world.mail)).run_once()
    assert world.reporter.of(SenderParseFailing) == []


def test_sender_parse_failing_group_text_has_counts_only():
    from qianshu.approval.adapters import ReportAdapter
    from qianshu.approval.ports import SenderParseFailing
    from qianshu.feishu import report as R
    group = ReportAdapter(None, lambda r: r).convert(SenderParseFailing(parsed=1, total=20))
    assert not R.needs_person(group)
    text = R.format_message(group, lambda s: s)
    assert "1/20" in text and "@" not in text


def test_drill_preface_config_and_first_line(tmp_path):
    from qianshu.approval.adapters import drill_summary
    from qianshu.config import approval_config
    from qianshu.feishu import report as R
    path = tmp_path / "approval.env"
    base = (f"QIANSHU_APPROVAL_MODE=dryrun\nQIANSHU_APPROVAL_OWNER_ADDRESS={OWNER}\n"
            f"QIANSHU_APPROVAL_STATE_PATH={tmp_path / 's.sqlite3'}\nQIANSHU_APPROVAL_DRILL_DIR={tmp_path / 'd'}\n")
    path.write_text(base, encoding="utf-8")
    assert approval_config(path).drill_preface == ""
    path.write_text(base + "QIANSHU_APPROVAL_DRILL_PREFACE=说明：上一条演练汇总作废\n", encoding="utf-8")
    preface = approval_config(path).drill_preface
    assert preface == "说明：上一条演练汇总作废"

    world = World(tmp_path, mode="dryrun", live_since=None, drill_preface=preface)
    _fill(world, owner=1, other=0, applications=1)
    world.run()
    from qianshu.approval.ports import DrillSummary
    [event] = world.reporter.of(DrillSummary)
    text = R.format_message(drill_summary(event.stats), lambda s: s)
    assert text.split("\n")[0] == preface
    # 不配置时第一行不变
    plain = dict(event.stats)
    plain.pop("preface", None)
    assert R.format_message(drill_summary(plain), lambda s: s).startswith("演练汇总")
