"""060 主路：测试档、正式档、停写位、结果未知、索引重建、读失败、每日上限（合成数据）。"""

from datetime import timedelta

import pytest
from approval_fakes import OTHER, OWNER, T0, World

from qianshu.approval.__main__ import main as cli
from qianshu.approval.ports import (
    TEST_PREFIX, ArchiveOutcome, Built, DailyParseLimit, Failed, MailboxRebuilt, Mismatch, NotApproved, NotBuilt,
    ReadFailing, ReadRecovered, ResultUnknown, StopWrite, TestDeleteResult, Unknown,
)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _live_app(world, n, text="同意", when=T0, sender=OWNER):
    world.mail.application(f"<app{n}@example.org>")
    world.mail.reply(f"<rep{n}@example.com>", f"<app{n}@example.org>", text, when=when, sender=sender)


# ---------- 判定 ----------

def test_disagree_target_reports_and_never_parses(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    _live_app(world, 1, "不同意，请再确认")
    world.run()
    [event] = world.reporter.of(NotApproved)
    assert "不同意" in event.reason and event.authored is None  # 审核 #9：不带回复正文
    assert world.parser.calls == [] and world.mingdao.calls == []


def test_no_agree_word_target_reports_live_stays_silent(world):
    _live_app(world, 1, "收到，稍后看")
    world.run()
    assert world.reporter.events == [] and world.parser.calls == []
    other = World(world.tmp / "t", mode="test", targets=("<rep1@example.com>",))
    other.mail = world.mail
    other.run()
    assert [e.reason for e in other.reporter.of(NotApproved)] == ["新写部分没有「同意」"]


def test_question_forms_are_not_approval(world):
    for n, text in enumerate(["是否同意？", "同意吗", "暂不同意", "OK", "可以"], 1):
        _live_app(world, n, text)
    world.run()
    assert world.parser.calls == [] and world.mingdao.count("create") == 0


def test_uncut_reply_is_not_approval(world):
    _live_app(world, 1, "同意\n> 引用里也有同意")
    world.run()
    [event] = world.reporter.of(NotApproved)
    assert event.reason.startswith("新写部分切不准") and world.mingdao.count("create") == 0


def test_other_sender_ignored_in_live_and_reported_for_target(world):
    _live_app(world, 1, sender=OTHER)
    world.run()
    assert world.parser.calls == [] and world.reporter.events == []
    other = World(world.tmp / "t", mode="test", targets=("<rep1@example.com>",))
    other.mail = world.mail
    other.run()
    assert [e.reason for e in other.reporter.of(NotApproved)] == ["非产品负责人发件"]
    assert other.mingdao.count("create") == 0


def test_reply_to_unknown_application_not_built(world):
    world.mail.reply("<rep1@example.com>", "<missing@example.org>")
    world.run()
    [event] = world.reporter.of(NotBuilt)
    assert event.application_id is None and "找不到" in event.reasons[0][1]
    assert world.parser.calls == []


# ---------- 正式档 ----------

def test_live_builds_after_archive_with_archive_link(world):
    _live_app(world, 1)
    world.run()
    assert world.archive.calls == [("<app1@example.org>", False)]
    assert world.mingdao.calls[1] == ("create", "甲国-合成政策", "https://docs.example.invalid/archive")
    [built] = world.reporter.of(Built)
    assert built.record_id == "rec101" and not built.test and built.authored == "同意"
    assert [r["status"] for r in world.ledger.sends()] == ["match"]


def test_live_skips_replies_before_watermark_and_registered_targets(world):
    world.targets = ("<rep2@example.com>",)
    _live_app(world, 1, when=T0 - timedelta(days=2))
    _live_app(world, 2)
    world.run()
    assert world.parser.calls == [] and world.mingdao.count("create") == 0


def test_repeated_approval_builds_once(world):
    _live_app(world, 1)
    world.mail.reply("<rep1b@example.com>", "<app1@example.org>", "同意，谢谢", when=T0 + timedelta(minutes=5))
    world.run(times=2)
    assert world.mingdao.count("create") == 1 and len(world.parser.calls) == 1
    [dup] = world.reporter.of(NotBuilt)
    assert "重复同意" in dup.reasons[0][1]


def test_archive_failure_or_unknown_blocks_batch(world):
    world.archive.result = Failed("合成失败")
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0
    assert [e.outcome for e in world.reporter.of(ArchiveOutcome)] == ["failed"]
    assert "存档失败" in world.reporter.of(NotBuilt)[0].reasons[0][1]


def test_unknown_create_is_never_resent(world):
    world.mingdao.create_result = Unknown("超时")
    _live_app(world, 1)
    world.run(times=3)
    assert world.mingdao.count("create") == 1 and world.mingdao.count("lookup") == 1
    [event] = world.reporter.of(ResultUnknown)
    assert event.lookup == "not_found"
    assert [r["status"] for r in world.ledger.sends()] == ["unknown"]


def test_create_registered_as_sent_before_call(world):
    seen = []
    original = world.mingdao.create

    def create(item, url):
        seen.append([r["status"] for r in world.ledger.sends()])
        return original(item, url)

    world.mingdao.create = create
    _live_app(world, 1)
    world.run()
    assert seen == [["sent"]]


def test_mismatch_sets_stop_and_blocks_all_later_creates(world):
    """应判红：回读不一致后停写，后续申请零 create，直到守望者清除。"""
    from approval_fakes import item
    world.mingdao.items = [item("1", "甲国-合成一"), item("2", "甲国-合成二")]
    world.mingdao.readback_result = Mismatch(("gift_days",))
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 1  # 本批第二条被停写位挡住
    [stop] = world.reporter.of(StopWrite)
    assert stop.fields == ("gift_days",)
    assert world.ledger.stop_active() is not None
    assert any("停写位生效" in reason for _, reason in world.reporter.of(NotBuilt)[0].reasons)

    world.mingdao.readback_result = __import__("qianshu.approval.ports", fromlist=["Match"]).Match()
    _live_app(world, 2, when=T0 + timedelta(minutes=10))
    world.run(times=3)
    assert world.mingdao.count("create") == 1
    assert len(world.parser.calls) == 1  # 停写期间不占用、不解析
    later = [e for e in world.reporter.of(NotBuilt) if e.application_id == "<app2@example.org>"]
    assert len(later) == 1 and "停写位生效" in later[0].reasons[0][1]  # 只提示一次

    assert cli(["clear-stop", "--state", str(world.tmp / "state.sqlite3"), "--note", "G0 核实"]) == 0
    world.run()
    assert world.mingdao.count("create") == 3  # 清除后第二封申请的两条照常建
    history = world.ledger.stop_history()
    assert history[0]["cleared_at"] and history[0]["cleared_note"] == "G0 核实"


def test_readback_failure_counts_as_mismatch(world):
    world.mingdao.readback_result = Unknown("超时")
    _live_app(world, 1)
    world.run()
    assert world.ledger.stop_active() is not None and world.reporter.of(StopWrite)


def test_duplicate_or_in_batch_same_name_not_built(world):
    from approval_fakes import item
    world.mingdao.items = [item("1", "同名"), item("2", "同名"), item("3", "已有", duplicate=True),
                           item("4", "不可建", buildable=False, reason="本国缺模板")]
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0
    reasons = dict((k, v) for k, v in world.reporter.of(NotBuilt)[0].reasons if k != "同名")
    assert reasons == {"已有": "平台已有同名记录", "不可建": "本国缺模板"}


# ---------- 测试档 ----------

def test_test_mode_prefix_one_create_and_single_delete(world):
    from approval_fakes import item
    world.mode, world.targets, world.live_since = "test", ("<rep1@example.com>",), None
    world.mingdao.items = [item("1", "甲国-一"), item("2", "甲国-二")]
    world.mingdao.delete_result = Failed("50013")
    _live_app(world, 1, when=T0 - timedelta(days=200))  # 历史回复，不受水位限制
    world.run(times=3)
    creates = [c for c in world.mingdao.calls if c[0] == "create"]
    assert creates == [("create", TEST_PREFIX + "甲国-一", "https://docs.example.invalid/archive")]
    assert world.archive.calls == [("<app1@example.org>", True)]
    deletes = [c for c in world.mingdao.calls if c[0] == "delete"]
    assert deletes == [("delete", "rec101", TEST_PREFIX + "甲国-一")]
    [result] = world.reporter.of(TestDeleteResult)
    assert result.outcome == "failed" and result.reason == "50013"
    assert world.reporter.of(Built)[0].test
    assert ("【测试】甲国-二", "测试档每次至多建 1 张") in world.reporter.of(NotBuilt)[0].reasons


def test_test_mode_keeps_record_after_mismatch(world):
    """审核 P1-6 改判：回读不一致的测试单保留不删。"""
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.readback_result = Mismatch(("user_tags",))
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("delete") == 0 and world.ledger.stop_active() is not None


def test_test_mode_refuses_item_without_prefix(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.plan = lambda *args: __import__(
        "qianshu.approval.ports", fromlist=["Plan"]).Plan((__import__("approval_fakes").item(),))
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0
    assert "前缀" in world.reporter.of(NotBuilt)[0].reasons[0][1]


def test_test_mode_quota_one_across_targets(world):
    world.mode, world.targets = "test", ("<rep1@example.com>", "<rep2@example.com>")
    _live_app(world, 1)
    _live_app(world, 2)
    world.run()
    assert world.mingdao.count("create") == 1
    assert any("已建过 1 张" in e.reasons[0][1] for e in world.reporter.of(NotBuilt))


def test_test_mode_unknown_does_not_delete(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.create_result = Unknown()
    _live_app(world, 1)
    world.run(times=2)
    assert world.mingdao.count("create") == 1 and world.mingdao.count("delete") == 0


# ---------- 收信 ----------

def test_uidvalidity_change_rebuilds_index_without_stalling(world):
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 1
    world.mail.folders["sent"].uidvalidity = 99
    world.mail.folders["inbox"].uidvalidity = 98
    _live_app(world, 2, when=T0 + timedelta(minutes=10))
    world.run()
    assert [e.folder for e in world.reporter.of(MailboxRebuilt)] == ["已发送", "收件箱"]
    assert world.ledger.folder_state("sent") == (99, world.mail.folders["sent"].uidnext)
    assert world.mingdao.count("create") == 2  # 重建后照常处理新回复，旧回复不重建
    world.run()
    assert len(world.reporter.of(MailboxRebuilt)) == 2


def test_index_is_incremental_and_batched(world):
    from qianshu.approval.mailbox import sync_index
    for n in range(5):
        world.mail.application(f"<a{n}@example.org>")
    sync_index(world.mail, world.ledger, world.reporter.report, batch=2)
    first = world.mail.header_calls
    sync_index(world.mail, world.ledger, world.reporter.report, batch=2)
    assert first == 3 and world.mail.header_calls == first  # 无新信时不再取头部
    assert len(world.ledger.headers("inbox")) == 5


def test_read_failure_notice_after_one_hour_and_recovery(world):
    world.mail.fail = True
    engine = world.engine()
    engine.run_once()
    world.clock.value += timedelta(minutes=59)
    engine.run_once()
    assert world.reporter.events == []
    world.clock.value += timedelta(minutes=2)
    engine.run_once()
    engine.run_once()
    assert len(world.reporter.of(ReadFailing)) == 1
    world.mail.fail = False
    engine.run_once()
    engine.run_once()
    [recovered] = world.reporter.of(ReadRecovered)
    assert recovered.until - recovered.since >= timedelta(hours=1)


def test_short_read_failure_recovers_silently(world):
    world.mail.fail = True
    engine = world.engine()
    engine.run_once()
    world.mail.fail = False
    engine.run_once()
    assert world.reporter.events == []


# ---------- 每日上限 ----------

def test_daily_parse_limit_defers_and_notifies_once(world):
    world.daily_parse_limit = 1
    for n in (1, 2, 3):
        _live_app(world, n, when=T0 + timedelta(minutes=n))
    world.run(times=3)
    assert len(world.parser.calls) == 1
    assert len(world.reporter.of(DailyParseLimit)) == 1
    world.clock.value += timedelta(days=1)
    world.run()
    assert len(world.parser.calls) == 2  # 次日续上一封
    assert len(world.reporter.of(DailyParseLimit)) == 2


def test_off_mode_does_nothing(world):
    world.mode = "off"
    _live_app(world, 1)
    world.run()
    assert world.mail.header_calls == 0 and world.reporter.events == []


def test_reporter_failure_does_not_break_round(world):
    def boom(event):
        raise RuntimeError("合成")
    world.reporter.report = boom
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 1


def test_not_built_reasons_are_categorized(world):
    from approval_fakes import item
    world.mingdao.items = [item("1", "甲", buildable=False, reason_code="公司不确定：需申请人补充", reason="公司不确定"),
                           item("2", "乙", buildable=False, reason="缺标签：需配置人先建"),
                           item("3", "丙", buildable=False, reason="本国缺模板")]
    _live_app(world, 1)
    world.run()
    [event] = world.reporter.of(NotBuilt)
    assert event.categories == ("needs_applicant", "needs_configurer", "other")
    assert world.mingdao.count("create") == 0


# ---------- G622：今天与日期平移 ----------

def test_test_mode_shifts_dates_to_today_keeping_duration(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.enforce_start = True
    _live_app(world, 1, when=T0 - timedelta(days=150))
    world.run()
    today = world.clock.value.date()
    assert world.parser.todays == [today]
    assert ("plan", __import__("qianshu.approval.ports", fromlist=["Mode"]).Mode.TEST, today) in world.mingdao.calls
    [built] = world.reporter.of(Built)
    assert (built.shift_days, built.original_start, built.original_end) == (192, "2026-06-01", "2026-06-30")
    [created] = [c for c in world.mingdao.calls if c[0] == "create"]
    assert created[1] == TEST_PREFIX + "甲国-合成政策"


def test_test_mode_shifted_item_still_checked_by_rules(world):
    from approval_fakes import item
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    long = item(values={"policy_name": "长", "gift_days": 3, "start_date": "2026-01-01", "end_date": "2026-12-31"})
    world.mingdao.items = [long]
    from qianshu.approval.ports import Parsed
    world.parser.result = Parsed(("草稿",), country="甲国", original_dates=(("2026-01-01", "2026-12-31"),))
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0
    assert world.reporter.of(NotBuilt)[0].reasons[0][1] == "合成规则：时长超限"


def test_test_mode_refuses_unshifted_item(world):
    from approval_fakes import item
    from qianshu.approval.ports import Plan
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.plan = lambda *args: Plan((item(name=TEST_PREFIX + "未平移"),))
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0
    assert "未平移" in world.reporter.of(NotBuilt)[0].reasons[0][1]


def test_live_mode_uses_real_today_without_shift(world):
    from approval_fakes import item
    from qianshu.approval.ports import Plan
    _live_app(world, 1)
    world.run()
    [built] = world.reporter.of(Built)
    assert built.shift_days is None and world.parser.todays == [world.clock.value.date()]
    world.mingdao.plan = lambda *args: Plan((item(name="被平移", shift_days=3),))
    _live_app(world, 2, when=T0 + timedelta(minutes=5))
    world.run()
    assert world.mingdao.count("create") == 1
    assert world.reporter.of(NotBuilt)[0].reasons[0][1] == "正式单不得平移日期"


# ---------- 副本与遮盖 ----------

def test_sent_copies_processed_once(world):
    world.mail.application("<app1@example.org>")
    for _ in range(3):  # 同一 Message-ID 三份副本，UID 连续
        world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.run(times=2)
    assert len(world.parser.calls) == 1 and world.mingdao.count("create") == 1
    assert world.reporter.of(NotBuilt) == []


def test_application_headers_masked_before_parse(world):
    world.mail.add("inbox", "<app1@example.org>", "configurer@example.com", T0 - timedelta(hours=1),
                   "请领导审批\n---- 转发邮件 ----\n发件人：合成人 <p@example.org>\n抄送：名单甲, 名单乙\n主题：合成\n\n正文")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.run()
    [text] = world.parser.calls
    assert "@" not in text and "名单甲" in text and "正文" in text  # G635：只遮地址，显示名保留


@pytest.mark.parametrize("result, why", [(Failed("prepare:outlet"), "【测试】存档失败，本批不建（prepare:outlet）"),
                                         (Unknown("create:unconfirmed"), "【测试】存档结果未知，本批不建（create:unconfirmed）"),
                                         (Failed("合成失败"), "【测试】存档失败，本批不建（unspecified）")])
def test_test_mode_archive_failure_blocks_create(world, result, why):
    """反向：测试档存档失败或未知 → create 0 次，额度不占用。"""
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.archive.result = result
    _live_app(world, 1)
    world.run(times=2)
    assert world.archive.calls == [("<app1@example.org>", True)]
    assert world.mingdao.count("create") == 0 and world.mingdao.count("delete") == 0
    assert world.reporter.of(NotBuilt)[0].reasons[0] == ("【测试】甲国-合成政策", why)
    assert world.ledger.test_sends_since_reset() == 0


@pytest.mark.parametrize("mode", ["test", "live"])
def test_empty_archive_link_never_calls_create(world, mode):
    from qianshu.approval.ports import Link
    world.mode, world.targets = mode, (("<rep1@example.com>",) if mode == "test" else ())
    world.archive.result = Link("")
    _live_app(world, 1)
    world.run()
    assert world.mingdao.count("create") == 0 and world.ledger.sends() == []
    assert any("存档链接为空" in r for e in world.reporter.of(NotBuilt) for _, r in e.reasons)
