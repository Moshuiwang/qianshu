"""第一轮审核（astra / Fable）11 项的回归用例；每项先在 d338a85 上判红（合成数据）。"""

import json
from datetime import date, timedelta
from pathlib import Path

import re

import pytest
from email import message_from_string, policy
from approval_fakes import OWNER, T0, World, item

from qianshu.approval.judge import judge_reply, judge_text
from qianshu.approval.ports import (
    TEST_PREFIX, Built, Failed, Mismatch, NotApproved, NotBuilt, ResultUnknown, StopWrite, TestDeleteResult,
)
from qianshu.mail.imap import MailError, MailUnavailable
from qianshu.mail.message import authored_reply

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _app(world, n, text="同意", when=T0, body="申请正文：合成政策一条"):
    world.mail.application(f"<app{n}@example.org>", text=body)
    world.mail.reply(f"<rep{n}@example.com>", f"<app{n}@example.org>", text, when=when)


def _restart(world):
    world.restart()
    return world.engine()


class Crash(BaseException):
    """模拟进程在端口调用中途被杀。"""


# ---------- 1. 启动时收尾未完成的申请 ----------

def test_recover_sent_without_record_reads_back_once(world):
    original = world.mingdao.create

    def crash(item, url):
        original(item, url)
        raise Crash
    world.mingdao.create = crash
    _app(world, 1)
    with pytest.raises(Crash):
        world.run()
    engine = _restart(world)
    engine.run_once()
    engine.run_once()
    assert world.mingdao.count("create") == 1 and world.mingdao.count("lookup") == 1
    [unknown] = world.reporter.of(ResultUnknown)
    assert unknown.application_id == "<app1@example.org>" and unknown.lookup == "not_found"
    assert [r["status"] for r in world.ledger.sends()] == ["unknown"]


@pytest.mark.parametrize("second, stop", [("match", False), ("mismatch", True)])
def test_recover_created_without_readback(world, second, stop):
    calls = {"n": 0}

    def readback(record_id, item):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash
        return Mismatch(("gift_days",)) if second == "mismatch" else __import__(
            "qianshu.approval.ports", fromlist=["Match"]).Match()
    world.mingdao.readback = readback
    _app(world, 1)
    with pytest.raises(Crash):
        world.run()
    engine = _restart(world)
    engine.run_once()
    engine.run_once()
    assert calls["n"] == 2 and world.mingdao.count("create") == 1
    assert (world.ledger.stop_active() is not None) is stop
    assert bool(world.reporter.of(StopWrite)) is stop and bool(world.reporter.of(Built)) is not stop


def test_recover_claimed_without_record_reports_once(world):
    def crash(*args, **kwargs):
        raise Crash
    world.mingdao.plan = crash
    _app(world, 1)
    with pytest.raises(Crash):
        world.run()
    engine = _restart(world)
    engine.run_once()
    engine.run_once()
    notes = [e for e in world.reporter.of(NotBuilt) if "需人工核对" in e.reasons[0][1]]
    assert len(notes) == 1 and notes[0].reasons[0][1] == "申请已占用但未完成：需人工核对"
    assert world.mingdao.count("create") == 0


def test_recover_test_delete_in_flight_not_resent(world):
    """旧版本留下的 deleting 行：报删除结果未知，不重发（0.7.0 起主路不再发删除）。"""
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    send = world.ledger.register_send("test", "<app9@example.org>", "1", TEST_PREFIX + "甲", True, T0)
    world.ledger.update_send(send, "deleting", T0, record_id="rec9")
    engine = _restart(world)
    engine.run_once()
    engine.run_once()
    assert world.mingdao.count("delete") == 0
    [result] = world.reporter.of(TestDeleteResult)
    assert result.outcome == "unknown"
    assert [r["status"] for r in world.ledger.sends()] == ["delete_unknown"]


def test_recover_legacy_test_match_becomes_manual_delete(world):
    """0.7.0（G699）：旧版本留下的测试单 match（回读一致、未删）改记待人工删除，不调用删除。"""
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    send = world.ledger.register_send("test", "<app9@example.org>", "1", TEST_PREFIX + "甲", True, T0)
    world.ledger.update_send(send, "match", T0, record_id="rec9")
    engine = _restart(world)
    engine.run_once()
    engine.run_once()
    assert world.mingdao.count("delete") == 0 and world.mingdao.count("readback") == 0
    assert [(r["status"], r["record_id"]) for r in world.ledger.sends()] == [("manual_delete", "rec9")]


def test_recover_test_created_reads_back_then_manual_delete(world):
    """测试单建成后、回读前进程中断：重启补回读，一致即记待人工删除，不调用删除。"""
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    calls = {"n": 0}
    original = world.mingdao.readback

    def readback(record_id, item):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash
        return original(record_id, item)
    world.mingdao.readback = readback
    _app(world, 1)
    with pytest.raises(Crash):
        world.run()
    engine = _restart(world)
    engine.run_once()
    engine.run_once()
    assert calls["n"] == 2 and world.mingdao.count("create") == 1 and world.mingdao.count("delete") == 0
    assert [r["status"] for r in world.ledger.sends()] == ["manual_delete"]
    [built] = world.reporter.of(Built)
    assert built.test and built.name.startswith(TEST_PREFIX)


# ---------- 2. 多个正文段一起判定 ----------

def test_plain_agree_html_disagree_is_not_approval():
    verdict = judge_reply((("text/plain", "同意"), ("text/html", "<p>暂不同意</p>")))
    assert not verdict.approved


def test_new_format_html_part_is_cut_too():
    html = "<div>同意</div><div>---- 回复的原邮件 ----</div><div>是否同意？</div>"
    plain = "同意\n---- 回复的原邮件 ----\n是否同意？"
    assert judge_reply((("text/plain", plain), ("text/html", html))).approved


# ---------- 3. 原申请带附件或内嵌业务图片 ----------

@pytest.mark.parametrize("parts, built", [
    ([("application/pdf", 50_000)], False),
    ([("image/jpeg", 400_000)], False),
    ([], True),                                # 签名小图由 unparsed_parts 排除，见下一条用例
])
def test_application_attachments_go_manual(world, parts, built):
    world.mail.attachments_by_mid["<app1@example.org>"] = parts
    _app(world, 1)
    world.run()
    assert (world.mingdao.count("create") == 1) is built
    if not built:
        assert world.parser.calls == [] and world.archive.calls == []
        assert world.reporter.of(NotBuilt)[0].reasons[0][1] == "申请含附件 / 图片未解析，交人工"


def test_structure_walker_counts_business_parts():
    from qianshu.approval.mailbox import unparsed_parts
    structure = [
        [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"BASE64", b"120", b"2"],
        [[b"TEXT", b"HTML", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"BASE64", b"300", b"5"],
         [b"IMAGE", b"PNG", [b"NAME", b"sig.png"], b"<s1>", b"NIL", b"BASE64", b"2000"],
         [b"IMAGE", b"JPEG", [b"NAME", b"table.jpg"], b"<s2>", b"NIL", b"BASE64", b"300000"],
         b"RELATED", [b"TYPE", b"text/html"]],
        [b"APPLICATION", b"PDF", [b"NAME", b"a.pdf"], b"NIL", b"NIL", b"BASE64", b"90000", b"NIL",
         [b"ATTACHMENT", [b"FILENAME", b"a.pdf"]]],
        [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"BASE64", b"50", b"1", b"NIL",
         [b"ATTACHMENT", [b"FILENAME", b"note.txt"]]],
        b"MIXED",
    ]
    assert unparsed_parts(structure, _plain_mime) == (("image/jpeg", 300000), ("application/pdf", 90000), ("text/plain", 50))


# ---------- 4. 同批重名按 name_key ----------

def test_in_batch_duplicate_by_name_key(world):
    world.mingdao.items = [item("1", "甲国 政策Ａ"), item("2", "甲国  政策A"), item("3", "甲国-另一条")]
    _app(world, 1)
    world.run()
    assert [c[1] for c in world.mingdao.calls if c[0] == "create"] == ["甲国-另一条"]


# ---------- 5. 测试档按原始起止日期平移（真实 Pipeline 回调产物） ----------

def _real_parser(monkeypatch):
    import sys
    monkeypatch.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    from tests.protocol_fixtures import fixed_reply

    from qianshu.approval.parsing import PipelineParser
    from qianshu.pipeline import Pipeline
    body = ("赞比亚占位申请。\n申请开始日期 2026-06-01，申请结束日期 2026-06-30。\n"
            "政策类型：定向政策。充30天送30天。")
    row = {
        "country": {"value": "赞比亚", "evidence": ["赞比亚占位申请。"]},
        "policy_type": {"value": "定向政策", "evidence": ["政策类型：定向政策"]},
        "start_date": {"value": "2026-06-01", "evidence": ["申请开始日期 2026-06-01"]},
        "end_date": {"value": "2026-06-30", "evidence": ["申请结束日期 2026-06-30"]},
        "recharge_days": {"value": 30, "evidence": ["充30天"]},
        "gift_days": {"value": 30, "evidence": ["送30天"]},
    }
    reply = json.dumps(fixed_reply(body, [row]), ensure_ascii=False)

    def make(on_review, today):
        return Pipeline(model=lambda *, system, user: reply, tag_dates={}, today=lambda: today,
                        companies_file=ROOT / "tests/parse/fixtures/companies.tsv", on_review=on_review)
    return PipelineParser(make), body


def test_real_pipeline_carries_original_dates_before_r1(monkeypatch):
    parser, body = _real_parser(monkeypatch)
    parsed = parser.parse(body, date(2026, 12, 10))
    assert parsed.original_dates == (("2026-06-01", "2026-06-30"),)
    assert parsed.drafts[0].draft.start_date.value == "2026-12-10"  # R1 已把开始日期改成今天


def test_test_mode_shift_from_original_dates_with_real_pipeline(world, monkeypatch):
    parser, body = _real_parser(monkeypatch)
    world.parser = parser
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    _app(world, 1, body=body)
    world.run()
    [built] = world.reporter.of(Built)
    today = world.clock.value.date()
    assert built.original_start == "2026-06-01" and built.original_end == "2026-06-30"
    assert built.shift_days == (today - date(2026, 6, 1)).days


def test_test_mode_refuses_shift_from_rewritten_start(world):
    from qianshu.approval.ports import Parsed
    world.parser.result = Parsed(("草稿",), country="甲国", original_dates=(("2026-06-01", "2026-06-30"),))
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    real_plan = world.mingdao.plan
    today = world.clock.value.date().isoformat()
    # 有缺陷的 plan：按 R1 改写后的开始日期（今天）平移，平移 0 天
    world.mingdao.plan = lambda drafts, mode, country, today_, original_dates=(): real_plan(
        drafts, mode, country, today_, ((today, "2026-12-30"),))
    _app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0
    assert "原始日期" in world.reporter.of(NotBuilt)[0].reasons[0][1]


# ---------- 6. 测试单回读不一致：保留，不删 ----------

@pytest.mark.parametrize("result", [Mismatch(("user_tags",)), Failed("超时")])
def test_test_mismatch_keeps_record(world, result):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.readback_result = result
    _app(world, 1)
    world.run()
    assert world.mingdao.count("delete") == 0 and world.ledger.stop_active() is not None
    [stop] = world.reporter.of(StopWrite)
    assert stop.test and stop.record_id == "rec101"
    assert [r["status"] for r in world.ledger.sends()] == ["pending_guardian"]  # G626：待守望者核对
    assert world.ledger.sends()[0]["record_id"] == "rec101"
    from qianshu.approval.__main__ import main as cli
    import contextlib, io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cli(["status", "--state", str(world.tmp / "state.sqlite3")])
    assert "待守望者核对" in out.getvalue() and "rec101" in out.getvalue()


# ---------- 7. 单封读不出不阻塞后续 ----------

@pytest.mark.parametrize("broken", ["<rep1@example.com>", "<app1@example.org>"])
def test_unreadable_message_does_not_block_next(world, broken):
    world.mail.broken[broken] = MailError("无法解析邮件正文。")
    _app(world, 1)
    _app(world, 2, when=T0 + timedelta(minutes=1))
    world.run(times=3)
    assert world.mingdao.count("create") == 1
    notes = [e for e in world.reporter.of(NotBuilt) if e.reasons[0][1] == "邮件读不出，交人工"]
    assert len(notes) == 1 and notes[0].reply_id == "<rep1@example.com>"


def test_connection_failure_still_retries_whole_round(world):
    world.mail.broken["<rep1@example.com>"] = MailUnavailable("合成断线")
    _app(world, 1)
    world.run()
    assert world.reporter.events == []
    del world.mail.broken["<rep1@example.com>"]
    world.run()
    assert world.mingdao.count("create") == 1


# ---------- 8. 遮盖：表格头、无发件人起头、只剩显示名的续行 ----------

@pytest.mark.parametrize("text", [
    "---- 回复的原邮件 ----\n| 发件人 | 合成甲 <a@example.org> |\n| 发送时间 | 2026-12-01 |\n"
    "| 收件人 | 合成乙 <b@example.org> |\n| 抄送 | 合成丙; 合成丁 |\n| 主题 | 合成申请 |\n\n正文保留",
    "请审批\n收件人：合成乙\n抄送：合成丙\n    合成丁\n    合成戊\n主题：合成\n\n正文保留",
    "From: 合成甲\n合成乙 合成丙\n奇怪的一行\n\n正文保留",
])
def test_redact_only_addresses_regression(text):
    """G635：原「遮显示名 / 判不确定」用例改为回归：正文完整，地址已遮。"""
    _intact(text)


# ---------- 9. 收件箱同一 Message-ID 多份不建 ----------

def test_inbox_duplicate_application_not_built(world):
    world.mail.application("<app1@example.org>")
    _app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0 and world.parser.calls == []
    assert world.reporter.of(NotBuilt)[0].reasons[0][1] == "申请邮件不唯一，交人工"


# ---------- 10. 引文头识别更保守 ----------

@pytest.mark.parametrize("text", [
    "同意\nSomeone Example wrote:\n未加引用的原文",
    "同意\n合成某人于 2026-12-01 写道：\n未加引用的原文",
    "同意\n—— 回复的原邮件 ——\n原文",
    "同意 ---- 回复的原邮件 ---- 原文",
    "同意\n---- 转发的原邮件 ----\n原文",
])
def test_irregular_quote_headers_are_uncut(text):
    assert authored_reply("text/plain", text) is None


def test_no_separation_from_original_is_uncut(world):
    body = "合成申请正文第一行请领导审批\n充值三十天送三天"
    _app(world, 1, text="同意\n合成申请正文第一行请领导审批\n充值三十天送三天", body=body)
    world.run()
    assert world.mingdao.count("create") == 0 and world.parser.calls == []
    # G628 白名单后，新写部分混入原文整行时先被「除同意外还有其他内容」拦下；原文整行检查仍保留作额外拦截。
    assert world.reporter.of(NotApproved)[0].reason in ("新写部分除「同意」外还有其他内容，判为不确定",
                                                         "新写部分与原文之间没有分隔，切不准，交人工")


# ---------- 11. 补充排除词与条件句式 ----------

@pytest.mark.parametrize("text", ["不予同意", "拒绝同意", "不太同意", "待领导确认后同意", "如果没问题就同意",
                                  "同意后再上线", "待审批同意"])
def test_extra_negatives_and_conditionals(text):
    assert judge_text(text)[0] is False


def test_owner_constant_unchanged():
    assert OWNER.endswith("example.com") and TEST_PREFIX == "【测试】"


# ---------- G626：演练汇总的同标签拦截与续期判定 ----------

def test_drill_same_tag_block_and_renewal(tmp_path):
    from approval_fakes import World as W
    from qianshu.approval.drill import fingerprint
    from qianshu.approval.ports import Comparison, DrillSummary, FieldComparison, NotFound
    world = W(tmp_path, mode="dryrun", live_since=None)
    code = "平台已有同标签政策：合成标签"
    blocked = dict(buildable=False, reason_code=code, reason=code)
    world.mingdao.items = [
        item("1", "续期", existing_same_tag=(("rec-a", "2026-03-01", "2026-05-31"),), **blocked),
        item("2", "重叠", existing_same_tag=(("rec-b", "2026-06-15", "2026-07-15"),), **blocked),
        item("3", "无日期", **blocked),
        item("4", "对照取日期", **blocked),
        item("5", "普通"),
        # 演练档 plan 不拦同标签：可建条目带 existing_same_tag，同样计入「正式档会被拦下」
        item("6", "可建但同标签续期", existing_same_tag=(("rec-c", "2025-06-01", "2025-06-30"),)),
    ]

    def compare(it):
        world.mingdao.calls.append(("compare", it.name))
        if it.name == "对照取日期":
            return Comparison("rec-x", (FieldComparison("start_date", "different", "2026-06-01", "2026-01-01"),
                                        FieldComparison("end_date", "different", "2026-06-30", "2026-01-31")))
        return NotFound()
    world.mingdao.compare_existing = compare
    when = T0 - timedelta(days=3)
    world.mail.application("<app1@example.org>", when=when)
    world.mail.reply("<rep1@example.com>", "<app1@example.org>", when=when)
    world.run()
    stats = world.reporter.of(DrillSummary)[0].stats
    assert stats["same_tag"] == {"blocked": 5, "renewal": 3, "overlap": 1, "undetermined": 1}
    record = json.loads((tmp_path / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.json").read_text())
    verdicts = [i["same_tag"]["verdict"] if i["same_tag"] else None for i in record["items"]]
    assert verdicts == ["renewal", "overlap", "unknown", "renewal", None, "renewal"]
    assert record["items"][5]["buildable"] is True and record["items"][5]["same_tag"]["records"][0][0] == "rec-c"
    assert "无法判定" in (tmp_path / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.md").read_text()


def _plain_mime(section):
    """合成段头：普通正文段（无文件名）。"""
    return message_from_string("Content-Type: text/plain; charset=utf-8\n\n", policy=policy.default)


def _intact(body):
    """G635 回归：只遮邮箱地址，其余正文（含显示名、短句、名单续行）一字不改。"""
    from qianshu.approval.redact import EMAIL_MASK, redact
    out = redact(body)
    assert "@" not in out
    assert out.split(EMAIL_MASK) == re.split(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", body)
    return out
