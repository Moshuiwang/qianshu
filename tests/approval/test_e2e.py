"""S-1-4 端到端合成测试：主路 + 适配层 + 合成 Flow / 存档 / 真实 Reporter，三档全链路（第 4、5 项）。"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from approval_fakes import OTHER, OWNER, T0
from e2e_fakes import ARCHIVE_URL, CONFIGURATOR, E2E, Spec

from qianshu.mingdao import flow as F

FUTURE = dict(start="2026-12-20", end="2027-01-20")


@pytest.fixture
def e2e(tmp_path):
    world = E2E(tmp_path)
    yield world
    world.ledger.close()


def _no_submit(world):
    # 替身上没有提交、撤回方法：任何调用都会失败并记下（第 4 项）。
    assert world.flow.forbidden == []
    assert not any(hasattr(F.Flow, name) for name in ("submit", "withdraw"))


# ---------------------------------------------------------------- 演练档

def test_dryrun_writes_nothing_and_posts_one_summary(e2e):
    e2e.mode, e2e.live_since = "dryrun", None
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.application("<a2@example.org>", [Spec("XB_gold", country="乙国", **FUTURE)])
    e2e.flow.platform["99999999-0000-4000-8000-000000000000"] = {"c_name": "XB_gold", "c_start": "2026-12-20"}
    e2e.flow.missing.add("乙国")
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    e2e.mail.reply("<r2@example.com>", "<a2@example.org>", when=T0 - timedelta(days=2))
    e2e.mail.reply("<r3@example.com>", "<a1@example.org>", "暂不同意", when=T0 - timedelta(days=1))  # G673 换用否定回复
    e2e.run(times=2)
    assert e2e.flow.count("create") == 0 and e2e.flow.count("delete") == 0
    assert e2e.publish.calls == []
    assert len(e2e.sent) == 1 and e2e.sent[0].startswith("演练汇总（演练，未写入）")
    assert "本国缺配置：1 条" in e2e.sent[0]
    summary = json.loads((e2e.tmp / "drill" / "summary.json").read_text())
    assert summary["replies"]["approved"] == 2 and summary["replies"]["whitelist_missed"] == 1
    assert summary["totals"]["buildable"] == 1 and summary["totals"]["blocked"] == 1
    # 演练以同意回复日为「今天」（G622），R1 不改写未来日期。
    assert {call[3] for call in e2e.flow.calls if call[0] == "plan"} == {(T0 - timedelta(days=3)).date(),
                                                                           (T0 - timedelta(days=2)).date()}
    _no_submit(e2e)


def test_dryrun_same_name_is_comparison_target_not_block(e2e):
    e2e.mode, e2e.live_since = "dryrun", None
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.flow.platform["99999999-0000-4000-8000-000000000000"] = {"c_name": "XA_gold", "c_start": "2026-12-20",
                                                                 "c_end": "2027-01-31"}
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    e2e.run()
    [record] = [json.loads(p.read_text()) for p in (e2e.tmp / "drill").glob("*.json") if p.name != "summary.json"]
    [item] = record["items"]
    assert item["buildable"] and item["duplicate"]
    fields = {f["field"]: f["status"] for f in item["comparison"]["fields"]}
    assert fields["start_date"] == "same" and fields["end_date"] == "different"
    assert item["name_check"]["match"] is True
    assert "_written" not in item["values"]
    assert e2e.flow.count("create") == 0


# ---------------------------------------------------------------- 测试档

def _test_world(e2e, **flow):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.application("<a1@example.org>", [Spec("XA_gold"), Spec("XA_silver")])
    e2e.application("<a2@example.org>", [Spec("XB_gold")])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.mail.reply("<r2@example.com>", "<a2@example.org>")   # 未登记：测试档不处理
    for key, value in flow.items():
        setattr(e2e.flow, key, value)


def test_test_mode_builds_one_with_archive_link_then_manual_delete(e2e):
    """0.7.0（G699）：测试单建成、回读一致后主路不调用删除；群里写「测试单请人工删除」（不 @），台账记待人工删除。"""
    _test_world(e2e)
    e2e.run(times=2)
    creates = [call for call in e2e.flow.calls if call[0] == "create"]
    assert len(creates) == 1
    _, name, cells = creates[0]
    assert name == "【测试】XA_gold"
    assert cells["c_url"] == ARCHIVE_URL                        # 先建存档，链接写进任务审批链接
    assert [test for _, test in e2e.publish.calls] == [True]    # 【测试】存档
    # 日期整体平移到今天起算（G622）；0.6.4.1（G690）测试档以平移后的开始日现查标签，结束日按标签结束日截断。
    today = e2e.clock().date()
    assert cells["c_start"] == today.isoformat() and e2e.flow.tag_ends[-1] == today.isoformat()
    assert e2e.flow.count("delete") == 0 and len(e2e.flow.records) == 1
    [notice] = e2e.messages("测试单请人工删除")
    assert "【测试】XA_gold" in notice and "<at " not in notice
    assert not e2e.messages("已删除")
    assert [(row["status"], row["test"]) for row in e2e.ledger.sends()] == [("manual_delete", 1)]
    assert e2e.messages("测试档每次至多建 1 张")
    assert e2e.pipeline.calls == 1                              # 只处理登记目标
    _no_submit(e2e)


def test_test_mode_readback_mismatch_keeps_record_and_stops(e2e):
    _test_world(e2e, corrupt={"c_start"})
    e2e.run(times=2)
    assert e2e.flow.count("create") == 1 and e2e.flow.count("delete") == 0
    assert len(e2e.flow.records) == 1                           # 保留不删
    assert e2e.ledger.stop_active() is not None
    [row] = e2e.ledger.sends()
    assert row["status"] == "pending_guardian" and row["detail"] == "开始日期"
    [alert] = e2e.messages("回读与写入不一致")
    assert alert.startswith(f'<at user_id="{CONFIGURATOR[0]}">')


def test_test_mode_never_calls_delete_across_rounds(e2e):
    """删除接口即使会失败也从不被主路调用（调用次数为 0），多轮后台账仍是待人工删除。"""
    _test_world(e2e, delete_fail=True)
    e2e.run(times=3)
    assert e2e.flow.count("delete") == 0
    assert not e2e.messages("删除未成功")
    [row] = e2e.ledger.sends()
    assert row["status"] == "manual_delete"


# ---------------------------------------------------------------- 正式档

def test_live_watermark_and_non_approvals_take_no_action(e2e):
    e2e.application("<a0@example.org>", [Spec("XA_old", **FUTURE)], when=T0 - timedelta(days=5))
    e2e.mail.reply("<r0@example.com>", "<a0@example.org>", when=T0 - timedelta(days=2))   # 水位之前
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", "不同意")
    e2e.mail.reply("<r2@example.com>", "<a1@example.org>", "好的，收到")
    e2e.mail.reply("<r3@example.com>", "<a1@example.org>", sender=OTHER)
    e2e.run(times=2)
    assert e2e.pipeline.calls == 0 and e2e.publish.calls == []
    assert e2e.flow.count("plan") == 0 and e2e.flow.count("create") == 0
    _no_submit(e2e)


def test_live_builds_once_even_when_approved_twice(e2e):
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.mail.reply("<r2@example.com>", "<a1@example.org>", when=T0 + timedelta(minutes=5))
    e2e.run(times=2)
    assert e2e.flow.count("create") == 1 and e2e.flow.count("delete") == 0
    assert [test for _, test in e2e.publish.calls] == [False]
    assert e2e.messages("已建单 1 条") and e2e.messages("重复同意不再建单")
    _no_submit(e2e)


def test_live_result_unknown_not_resent(e2e):
    e2e.flow.create_result = F.Unknown("建单结果未知")
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run(times=3)
    e2e.ledger.close()
    e2e.ledger = type(e2e.ledger)(e2e.tmp / "state.sqlite3")
    e2e.run()
    assert e2e.flow.count("create") == 1
    [alert] = e2e.messages("建单结果未知，未重发")
    assert alert.startswith("<at ") and "未找到同名记录" in alert


def test_live_one_country_missing_prerequisite_others_build(e2e):
    e2e.flow.missing.add("乙国")
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.application("<a2@example.org>", [Spec("XB_gold", country="乙国", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.mail.reply("<r2@example.com>", "<a2@example.org>")
    e2e.run()
    assert [call[1] for call in e2e.flow.calls if call[0] == "create"] == ["XA_gold"]
    assert e2e.messages("XB_gold：本公司缺该类型历史政策")


# ---------------------------------------------------------------- 写错即停（E-9）

def test_e9_red_input_wrong_write_stops_and_alerts(e2e):
    """E-9 应判红的输入：建单后回读不一致 → 停写位置位、群告警送达、后续申请写入为 0。"""
    e2e.flow.corrupt = {"c_end"}
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE), Spec("XA_silver", **FUTURE)])
    e2e.application("<a2@example.org>", [Spec("XB_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    assert e2e.ledger.stop_active() is not None                       # 停写位置位
    [alert] = e2e.messages("回读与写入不一致（结束日期）")              # 群告警送达
    assert alert.startswith(f'<at user_id="{CONFIGURATOR[0]}">') and "已停写" in alert
    assert e2e.messages("XA_silver：停写位生效，本批余项不建")
    e2e.flow.corrupt = set()
    e2e.mail.reply("<r2@example.com>", "<a2@example.org>", when=T0 + timedelta(minutes=10))
    e2e.run(times=2)
    assert [call[1] for call in e2e.flow.calls if call[0] == "create"] == ["XA_gold"]   # 后续申请写入 0
    assert e2e.publish.calls and len(e2e.publish.calls) == 1
    assert e2e.messages("停写位生效，待守望者核实清除后再处理")
