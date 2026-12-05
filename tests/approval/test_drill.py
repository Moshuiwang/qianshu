"""演练档批量回放（G602）：窗口、对不上、对照、回放上限、写入为 0、续跑（合成数据）。"""

import json
from datetime import timedelta

import pytest
from approval_fakes import OTHER, T0, World, item

from qianshu.approval.drill import fingerprint
from qianshu.approval.ports import DrillSummary, NotFound


@pytest.fixture
def world(tmp_path):
    return World(tmp_path, mode="dryrun", live_since=None)


def _pair(world, n, text="同意", days_ago=10, sender=None):
    when = T0 - timedelta(days=days_ago)
    world.mail.application(f"<app{n}@example.org>", when=when)
    kw = {"sender": sender} if sender else {}
    world.mail.reply(f"<rep{n}@example.com>", f"<app{n}@example.org>", text, when=when, **kw)


def _writes(world):
    return [c for c in world.mingdao.calls if c[0] in ("create", "delete", "lookup", "readback")]


def test_replay_writes_nothing_and_produces_files(world):
    _pair(world, 1)
    world.run()
    assert _writes(world) == [] and world.archive.calls == []
    stem = fingerprint("<app1@example.org>")[:16]
    record = json.loads((world.tmp / "drill" / f"{stem}.json").read_text())
    assert record["application_fp"] == fingerprint("<app1@example.org>")
    assert record["reply_fp"] == fingerprint("<rep1@example.com>")
    assert record["country"] == "甲国" and record["items"][0]["values"]["gift_days"] == 3
    assert (world.tmp / "drill" / f"{stem}.md").read_text().startswith("# 演练回放")
    summary = json.loads((world.tmp / "drill" / "summary.json").read_text())
    assert summary["by_country"]["甲国"]["rate"] == 1.0
    [event] = world.reporter.of(DrillSummary)
    assert event.stats["applications"]["parsed"] == 1
    assert (world.tmp / "drill" / f"{stem}.json").stat().st_mode & 0o077 == 0


def test_window_excludes_old_and_non_owner_replies(world):
    _pair(world, 1, days_ago=10)
    _pair(world, 2, days_ago=400)
    _pair(world, 3, sender=OTHER)
    world.run()
    assert len(world.parser.calls) == 1
    assert world.reporter.of(DrillSummary)[0].stats["replies"]["approved"] == 1


def test_unmatched_replies_counted(world):
    _pair(world, 1)
    world.mail.reply("<orphan@example.com>", "<nowhere@example.org>", when=T0 - timedelta(days=3))
    world.mail.add("sent", "<noref@example.com>", "owner@example.com", T0 - timedelta(days=3),
                   "同意\n---- 回复的原邮件 ----\n原文")
    _pair(world, 4, text="不同意")
    world.run()
    stats = world.reporter.of(DrillSummary)[0].stats
    assert stats["replies"]["unmatched"] == 2 and stats["replies"]["not_approved"] == 1
    assert len(world.parser.calls) == 1


def test_duplicate_name_goes_to_comparison_not_block(world):
    world.mingdao.items = [item("1", "已有一", duplicate=True), item("2", "缺模板", buildable=False,
                                                                       reason_code="missing_template",
                                                                       reason="本国缺模板",
                                                                       missing=("模板记录",))]
    _pair(world, 1)
    world.run()
    stats = world.reporter.of(DrillSummary)[0].stats
    country = stats["by_country"]["甲国"]
    assert country["buildable"] == 1 and country["blocked"] == 1
    assert country["reasons"] == {"missing_template": 1}
    assert country["compared"] == 1 and country["compared_with_diff"] == 1
    record = json.loads((world.tmp / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.json").read_text())
    comparison = record["items"][0]["comparison"]
    assert comparison["record_id"] == "rec-existing"
    assert [f["status"] for f in comparison["fields"]] == ["same", "different"]
    assert record["items"][1]["missing"] == ["模板记录"]
    assert [c[0] for c in world.mingdao.calls].count("compare") == 2  # 每条都尝试对照


def test_comparison_not_found_recorded(world):
    world.mingdao.items = [item(duplicate=True)]
    world.mingdao.compare_result = NotFound()
    _pair(world, 1)
    world.run()
    by_combo = world.reporter.of(DrillSummary)[0].stats["by_combo"]["定向 × 充值赠送"]
    assert by_combo["compared"] == 1 and by_combo["compared_with_diff"] == 1


def test_replay_limit_stops_and_reports_remaining(world):
    world.replay_limit = 2
    for n in range(1, 6):
        _pair(world, n, days_ago=n)
    world.run(times=2)
    assert len(world.parser.calls) == 2
    [event] = world.reporter.of(DrillSummary)
    assert event.stats["limit_reached"] and event.stats["remaining"] == 3
    assert event.stats["note"] == "已达回放上限，余 3 封未跑"


def test_replay_not_counted_in_daily_limit(world):
    world.daily_parse_limit = 1
    for n in range(1, 4):
        _pair(world, n, days_ago=n)
    world.run()
    assert len(world.parser.calls) == 3


def test_resume_after_restart_does_not_reparse(world):
    for n in range(1, 4):
        _pair(world, n, days_ago=n)
    original = world.parser.parse

    def crash_on_second(text, today):
        if len(world.parser.calls) == 1:
            world.parser.calls.append(text)
            raise KeyboardInterrupt
        return original(text, today)

    world.parser.parse = crash_on_second
    with pytest.raises(KeyboardInterrupt):
        world.run()
    world.restart()
    world.parser.parse = original
    world.run(times=2)
    assert len(world.parser.calls) == 3  # 第 1 封已完成、第 2 封中断计为已占用，只补第 3 封
    stats = world.reporter.of(DrillSummary)[0].stats
    assert stats["applications"]["parsed"] == 2 and stats["applications"]["interrupted"] == 1
    assert len(world.reporter.of(DrillSummary)) == 1


def test_resume_after_mail_failure_midway(world):
    for n in range(1, 4):
        _pair(world, n, days_ago=n)
    calls = {"n": 0}
    original = world.mail.body_parts

    def flaky(folder, uidvalidity, uid):
        calls["n"] += 1
        if calls["n"] == 5:
            from qianshu.mail.imap import MailUnavailable
            raise MailUnavailable("合成")
        return original(folder, uidvalidity, uid)

    world.mail.body_parts = flaky
    world.run(times=2)
    assert len(world.parser.calls) == 3 and len(world.reporter.of(DrillSummary)) == 1


def test_targets_restrict_replay(world):
    world.targets = ("<rep2@example.com>", "<ghost@example.com>")
    _pair(world, 1)
    _pair(world, 2, days_ago=900)  # 登记目标不受窗口限制
    world.run()
    assert len(world.parser.calls) == 1
    stats = world.reporter.of(DrillSummary)[0].stats
    assert stats["source"] == "targets" and stats["replies"]["missing_target"] == 1


def test_parse_failure_recorded(world):
    from qianshu.approval.ports import Parsed
    world.parser.result = Parsed((), failure="需人工核对全文")
    _pair(world, 1)
    world.run()
    stats = world.reporter.of(DrillSummary)[0].stats
    assert stats["applications"]["failed"] == {"parse_failed": 1}
    assert _writes(world) == []


def test_tag_availability_at_approval_time(world):
    from qianshu.approval.ports import TagInfo
    approved_at = T0 - timedelta(days=10)
    world.mingdao.items = [
        item("1", "甲国-一", company="甲公司", tags=(TagInfo("老标签", approved_at - timedelta(days=30)),
                                                   TagInfo("新标签", approved_at + timedelta(days=1)))),
        item("2", "甲国-二", company="乙公司", buildable=False, reason_code="缺标签：需配置人先建",
             reason="缺标签：需配置人先建", tags=(TagInfo("没建的标签", None),)),
        item("3", "甲国-三", company=None, buildable=False, reason_code="公司不确定：需申请人补充",
             reason="公司不确定：需申请人补充"),
    ]
    _pair(world, 1)
    world.run()
    record = json.loads((world.tmp / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.json").read_text())
    assert [t["status"] for t in record["items"][0]["tags"]] == ["available", "missing"]
    assert record["items"][1]["tags"] == [{"name": "没建的标签", "created_at": None, "status": "missing"}]
    assert [i["category"] for i in record["items"]] == [None, "needs_configurer", "needs_applicant"]
    stats = world.reporter.of(DrillSummary)[0].stats
    assert stats["by_company"]["甲公司"]["tag_rate"] == 0.5
    assert stats["by_company"]["乙公司"]["tag_rate"] == 0.0
    assert stats["by_company"]["公司不明"]["tag_rate"] is None
    combo = stats["by_combo"]["定向 × 充值赠送"]
    assert (combo["tags_total"], combo["tags_available"]) == (3, 1)
    assert combo["categories"] == {"needs_applicant": 1, "needs_configurer": 1, "rule_blocked": 0, "needs_review": 0,
                                   "system_issue": 0, "other": 0}
    assert "当时缺标签" in (world.tmp / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.md").read_text()


def test_drill_today_is_reply_date(world):
    world.mingdao.enforce_start = True
    _pair(world, 1, days_ago=200)
    world.run()
    reply_day = (T0 - timedelta(days=200)).date()
    assert world.parser.todays == [reply_day]
    assert ("plan", __import__("qianshu.approval.ports", fromlist=["Mode"]).Mode.DRYRUN, reply_day) in world.mingdao.calls
    record = json.loads((world.tmp / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.json").read_text())
    assert record["today"] == reply_day.isoformat()
    # 合成申请开始于 2026-06-01，早于回复日 → 按回复日判 R1 拦下（若按真实今天也会拦，故另看可建的对照）
    assert record["items"][0]["reason_code"] == ("R1" if reply_day > datetime_date(2026, 6, 1) else None)


def datetime_date(*args):
    from datetime import date
    return date(*args)


def test_drill_counts_logical_replies_and_copies(world):
    world.mail.application("<app1@example.org>", when=T0 - timedelta(days=5))
    for _ in range(3):
        world.mail.reply("<rep1@example.com>", "<app1@example.org>", when=T0 - timedelta(days=5))
    _pair(world, 2)
    world.run()
    replies = world.reporter.of(DrillSummary)[0].stats["replies"]
    assert replies["logical"] == 2 and replies["extra_copies"] == 2 and replies["approved"] == 2
    assert len(world.parser.calls) == 2


def test_robot_name_vs_configurator_name(world):
    world.mingdao.items = [
        item("1", "甲国 合成政策Ａ", company="甲公司", duplicate=True),     # 同名命中
        item("2", "甲国-合成二", company="甲公司"),                          # 另行对照到、名不同
        item("3", "甲国-合成三", company="乙公司"),                          # 对照不到
        item("4", "甲国  合成四", company="乙公司"),                         # 归一后一致
    ]
    world.mingdao.existing_names = {"甲国-合成二": "甲国-配置人改名", "甲国  合成四": "甲国 合成四"}
    _pair(world, 1)
    world.run()
    record = json.loads((world.tmp / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.json").read_text())
    checks = [i["name_check"] for i in record["items"]]
    assert checks[0] == {"robot": "甲国 合成政策Ａ", "configurator": "甲国 合成政策Ａ", "match": True}
    assert checks[1]["match"] is False and checks[1]["configurator"] == "甲国-配置人改名"
    assert checks[2] is None and checks[3]["match"] is True
    stats = world.reporter.of(DrillSummary)[0].stats["by_company"]
    assert (stats["甲公司"]["names_compared"], stats["甲公司"]["name_match_rate"]) == (2, 0.5)
    assert (stats["乙公司"]["names_compared"], stats["乙公司"]["name_match_rate"]) == (1, 1.0)
    md = (world.tmp / "drill" / f"{fingerprint('<app1@example.org>')[:16]}.md").read_text()
    assert "甲国-合成二 / 甲国-配置人改名 / 不一致" in md
