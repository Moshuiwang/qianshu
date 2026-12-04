"""0.6.3 F1–F3（Trace #221）：R8 只由明道云侧判定、拦截原因分层留痕、测试档口径可建数。合成数据，不连任何真实系统。"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from approval_fakes import T0
from e2e_fakes import E2E, Spec

from qianshu import validate as V
from qianshu.approval import adapters as AD
from qianshu.approval.ports import Mode
from qianshu.draft import DraftField, PackageRow, PolicyDraft
from qianshu.feishu import report as R
from qianshu.mingdao import flow as F

FUTURE = dict(start="2026-12-20", end="2027-01-20")


@pytest.fixture
def e2e(tmp_path):
    world = E2E(tmp_path)
    yield world
    world.ledger.close()


def _drill(e2e, *specs):
    e2e.mode, e2e.live_since = "dryrun", None
    e2e.pipeline.real_validate = True
    e2e.application("<a1@example.org>", list(specs))
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    e2e.run()
    [record] = [json.loads(p.read_text()) for p in (e2e.tmp / "drill").glob("*.json") if p.name != "summary.json"]
    summary = json.loads((e2e.tmp / "drill" / "summary.json").read_text())
    return record, summary


def _no_tag_dates(e2e):
    e2e.flow.tag_lookup = lambda lk, ctx, names, end: ("[]", ((names[0], "2026-01-01 08:00:00"),))


# ---------------------------------------------------------------- F1：解析侧不再产出 R8 占位

def _draft(end="2027-01-20"):
    return PolicyDraft(
        policy_name=DraftField(value="XA_gold"), maintain_mutual_exclusion_group=DraftField(value="是"),
        company=DraftField(value="合成公司"), policy_type=DraftField(value="定向政策"),
        start_date=DraftField(value="2026-12-20"), end_date=DraftField(value=end),
        benefit_type=DraftField(value="赠送时长"), trigger_once=DraftField(value="否"),
        cancel_on_downgrade=DraftField(value="否"), recharge_days=DraftField(value=30),
        gift_days=DraftField(value=3), repeat_bonus=DraftField(value="否"),
        effective_multiplier=DraftField(value=1), user_tags=DraftField(value=["XA_gold"]),
        packages=DraftField(value=[PackageRow(current_package="合成节目包")]),
        user_scope=DraftField(value="合成用户范围"), approval_url=DraftField(), approval_attachments=DraftField())


def test_f1_060_switch_drops_placeholder_other_entries_unchanged():
    today = date(2026, 12, 1)
    _, default = V.validate_draft(_draft(), today=today)
    assert any(e.reason == V.R8_TAG_DATE_UNKNOWN for e in default.errors)      # 050 试运行等入口照旧
    _, downstream = V.validate_draft(_draft(), today=today, facts=V.ValidationFacts(tag_end_checked_downstream=True))
    assert not [e for e in downstream.errors if e.rule == "R8"]
    # 有标签日期时照常判 R8，开关不影响。
    facts = V.ValidationFacts(latest_tag_end_date=date(2027, 1, 1), tag_end_checked_downstream=True)
    _, late = V.validate_draft(_draft(), today=today, facts=facts)
    assert [e.field for e in late.errors if e.rule == "R8"] == ["end_date"]


def test_f1_service_assembly_turns_switch_on():
    from pathlib import Path
    text = Path(AD.__file__).with_name("service.py").read_text(encoding="utf-8")
    assert "tag_end_checked_downstream=True" in text


def test_f1_live_tag_date_passes_r8_buildable(e2e):
    record, summary = _drill(e2e, Spec("XA_gold", **FUTURE))
    [item] = record["items"]
    assert item["buildable"] and item["parse_reasons"] == []
    assert item["mingdao"] == {"status": "buildable", "reason": None}
    assert summary["totals"]["buildable"] == 1


def test_f1_no_tag_date_blocked_with_r8_code_in_drill_output_and_ledger(e2e):
    _no_tag_dates(e2e)
    record, summary = _drill(e2e, Spec("XA_gold", **FUTURE))
    [item] = record["items"]
    assert not item["buildable"] and not item["buildable_test"]
    assert item["reason_code"] == F.R8_TAG_END_UNKNOWN == "R8 标签结束日期查不到"
    assert item["parse_reasons"] == [] and item["reason_side"] == "mingdao"
    assert summary["totals"]["reasons"] == {"R8 标签结束日期查不到": 1}
    assert summary["by_country"]["甲国"]["reasons"] == {"R8 标签结束日期查不到": 1}
    [row] = e2e.ledger.replay_items()
    assert row["reason_code"] == "R8 标签结束日期查不到" and row["mingdao_reason"] == "R8 标签结束日期查不到"
    assert AD.block_category(row["reason_code"]) == "缺标签"          # 群汇报归类不变（原「本条缺标签结束日期」）


def test_f1_no_tag_date_blocked_live(e2e):
    e2e.pipeline.real_validate = True
    _no_tag_dates(e2e)
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    assert e2e.flow.count("create") == 0
    assert e2e.messages("R8 标签结束日期查不到")


def test_f1_tag_end_earlier_than_policy_end_blocked(e2e):
    # Flow 返回可建、但带回的标签结束日期早于政策结束日期：明道云侧 R8 再核对拦下。
    e2e.flow.tag_lookup = lambda lk, ctx, names, end: ("[]", ((names[0], "2026-01-01 08:00:00"),),
                                                       ((names[0], "2027-01-01"),))
    record, summary = _drill(e2e, Spec("XA_gold", **FUTURE))
    [item] = record["items"]
    assert not item["buildable"] and item["reason_code"] == F.R8_TAG_END_EARLIER == "R8 标签结束日期早于政策结束"
    assert item["reason_side"] == "mingdao"
    assert summary["totals"]["reasons"] == {"R8 标签结束日期早于政策结束": 1}
    assert AD.block_category(item["reason_code"]) == "业务规则未通过"


def test_f1_flow_side_r8_messages_carry_r8():
    assert all(text.startswith("R8 ") for text in (F.R8_TAG_END_UNKNOWN, F.R8_TAG_END_EARLIER, F.R8_TAG_END_INVALID))


# ---------------------------------------------------------------- F2：两侧原因都留痕

def test_f2_parse_and_mingdao_reasons_both_recorded(e2e):
    e2e.flow.missing.add("甲国")                                        # 明道云侧：本公司缺该类型历史政策
    record, summary = _drill(e2e, Spec("XA_gold", start="2026-12-20", end="2027-02-30"))   # 解析侧：结束日期无效
    [item] = record["items"]
    assert {"field": "end_date", "code": "R8"} in item["parse_reasons"]
    assert item["mingdao"] == {"status": "blocked", "reason": "本公司缺该类型历史政策"}
    assert item["reason_side"] == "parse" and item["reason_code"].startswith("字段不全或不确定")
    [row] = e2e.ledger.replay_items()
    assert {"field": "end_date", "code": "R8"} in json.loads(row["parse_reasons"])
    assert row["mingdao_status"] == "blocked" and row["mingdao_reason"] == "本公司缺该类型历史政策"
    assert row["reason_side"] == "parse"
    totals = summary["totals"]
    assert totals["parse_reasons"]["end_date:R8"] == 1
    assert totals["mingdao_reasons"] == {"本公司缺该类型历史政策": 1}
    assert totals["reason_sides"] == {"parse": 1}
    # 落盘只放原因码、字段名与计数：不带申请原文、地址。
    raw = json.dumps(summary, ensure_ascii=False) + json.dumps(item["parse_reasons"], ensure_ascii=False)
    assert "@" not in raw and "合成场景" not in raw


def test_f2_mingdao_not_run_marked():
    adapter = AD.MingdaoAdapter(object())
    plan = adapter.plan(["不是草稿"], Mode.DRYRUN, "甲国", date(2026, 12, 1))
    [item] = plan.items
    assert item.mingdao_status == "not_run" and item.mingdao_reason is None
    assert item.reason_side == "parse" and item.parse_reasons == (("*", "structure"),)


def test_f2_old_ledger_version_refused(tmp_path):
    import sqlite3

    from qianshu.approval.ledger import Ledger, LedgerVersionError
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 4")
    db.execute("CREATE TABLE x (a)")
    db.close()
    path.chmod(0o600)
    with pytest.raises(LedgerVersionError):
        Ledger(path)


# ---------------------------------------------------------------- F3：测试档口径可建数

def _unverified(e2e):
    """替身 Flow 模拟「组合未在已验证清单」：照旧不建，演练档另带回其余门禁的判定（与 Flow.explore_unverified 同口径）。"""
    plan = e2e.flow.plan
    e2e.flow.explore_unverified = False

    def wrapped(export, mode, company):
        out = []
        for result in plan(export, mode, company):
            if mode == "测试":
                out.append(result)
            elif not e2e.flow.explore_unverified:
                out.append(F.Skip(result.item.index if isinstance(result, F.Buildable) else result.index,
                                  None, None, F.UNVERIFIED_COMBINATION))
            elif isinstance(result, F.Buildable):
                out.append(F.Skip(result.item.index, None, result.item.name, F.UNVERIFIED_COMBINATION,
                                  test_item=result.item))
            else:
                out.append(F.Skip(result.index, None, result.name, F.UNVERIFIED_COMBINATION,
                                  test_reason=result.reason))
        return out

    e2e.flow.plan = wrapped


def test_f3_unverified_combo_other_gates_pass_counts_as_buildable_test(e2e):
    _unverified(e2e)
    record, summary = _drill(e2e, Spec("XA_gold", **FUTURE))
    [item] = record["items"]
    assert item["buildable"] is False and item["buildable_test"] is True
    assert item["reason_code"] == "该类型尚未经真实回读验证"
    totals = summary["totals"]
    assert (totals["buildable"], totals["buildable_test"]) == (0, 1)
    for table in ("by_combo", "by_country", "by_company"):
        [bucket] = summary[table].values()
        assert (bucket["buildable"], bucket["buildable_test"]) == (0, 1)
    [row] = e2e.ledger.replay_items()
    assert row["buildable"] == 0 and row["buildable_test"] == 1
    [message] = e2e.sent
    assert "测试档口径可建 1 条" in message and "组合未验证：1 条" in message


def test_f3_unverified_combo_with_other_gate_failing_not_buildable_test(e2e):
    _unverified(e2e)
    _no_tag_dates(e2e)
    record, summary = _drill(e2e, Spec("XA_gold", **FUTURE))
    [item] = record["items"]
    assert item["buildable"] is False and item["buildable_test"] is False     # R8 查不到，测试档口径同样拦
    assert summary["totals"]["buildable_test"] == 0


def test_f3_parse_side_failure_not_buildable_test(e2e):
    _unverified(e2e)
    record, summary = _drill(e2e, Spec("XA_gold", start="2026-12-20", end="2027-02-30"))
    [item] = record["items"]
    assert item["buildable_test"] is False and summary["totals"]["buildable_test"] == 0


def test_f3_explore_only_in_drill(e2e):
    seen = []
    plan = e2e.flow.plan

    def spy(export, mode, company):
        seen.append((mode, e2e.flow.explore_unverified))
        return plan(export, mode, company)

    e2e.flow.explore_unverified = False
    e2e.flow.plan = spy
    adapter = AD.MingdaoAdapter(e2e.flow)
    for mode in (Mode.DRYRUN, Mode.LIVE):
        adapter.plan([], mode, "甲国", date(2026, 12, 1))   # 空草稿不调 Flow
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    assert seen == [("正式", False)] and e2e.flow.explore_unverified is False


def test_f3_group_summary_line():
    stats = {"replies": {"logical": 1}, "totals": {"buildable_test": 3}, "by_country": {}, "by_combo": {},
             "limit_reached": False, "remaining": 0}
    text = R.format_message(AD.drill_summary(stats), str)
    assert "测试档口径可建 3 条" in text
