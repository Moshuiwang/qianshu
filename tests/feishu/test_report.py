"""060 群汇报：各类事件格式化快照、@ 规则、遮盖与出口比对、演练只发一条汇总。合成数据。"""

from dataclasses import replace

import pytest

from qianshu.config import Config
from qianshu.feishu import report as r

_SECRET = "合成凭据值-0123456789"
_OWNER = ("ou_synthetic", "配置负责人")
_AT = '<at user_id="ou_synthetic">配置负责人</at>'
_MD = "https://" + "mingdao.example" + "/row/"


class Sent(list):
    def __call__(self, text):
        self.append(text)


def _reporter(**kwargs):
    sent = Sent()
    rep = r.Reporter(sent, _OWNER, Config({"MINGDAO_PASSWORD": _SECRET}), **kwargs)
    return rep, sent


SUMMARY = r.DrillSummary(
    replayed=12, unmatched=2,
    by_country=(("区域甲", 5, 8), ("区域乙", 0, 3)),
    by_combo=(("定向政策", "赠送天数", 4, 6), ("定向政策", "折扣", 1, 5)),
    block_reasons=(("组合未验证", 4), ("字段不全或不确定", 2)),
    cap_reached=True, remaining=7,
)

CASES = [
    (SUMMARY,
     "演练汇总（演练，未写入）：回放 12 封，对应不上 2 封。\n"
     "按国家可建率：\n- 区域甲：5/8（62%）\n- 区域乙：0/3（0%）\n"
     "按政策类型 × 优惠类型可建率：\n- 定向政策 × 赠送天数：4/6（67%）\n- 定向政策 × 折扣：1/5（20%）\n"
     "拦截原因：\n- 组合未验证：4 条\n- 字段不全或不确定：2 条\n"
     "已达回放上限，剩余 7 封未回放。"),
    (r.Created((r.CreatedItem("示例政策_01", _MD + "1"), r.CreatedItem("示例政策_02", _MD + "2")),
               "https://" + "feishu.cn/docx/Doc"),
     f"{_AT} 已建单 2 条（新建状态，待人工提交）：\n"
     f"- 示例政策_01：{_MD}1\n- 示例政策_02：{_MD}2\n本批存档：https://feishu.cn/docx/Doc"),
    (r.Unbuilt((r.UnbuiltItem("示例政策_03", "组合未验证"),), reply="同意\n发件人：合成者 <a@example.test>",
               fields=(("活动周期", "未确定"),)),
     f"{_AT} 未建单 1 条：\n【规则不放行，转人工】\n- 示例政策_03：组合未验证\n需补充或核对的字段：\n- 活动周期：未确定\n"
     "回复新写部分：同意\n[已脱敏]"),
    (r.ResultUnknown("建单", "示例政策_04"),
     f"{_AT} 「示例政策_04」建单结果未知，未重发，请核对明道云与存档后人工处理。"),
    (r.WrongWriteHalt("示例政策_05", _MD + "5", ("活动周期", "价格")),
     f"{_AT} 「示例政策_05」回读与写入不一致（活动周期、价格），已停写：本批余项与后续申请一律不建，"
     f"请人工核对：{_MD}5"),
    (r.TestOrder("【测试】示例政策_06", True, _MD + "6", True),
     f"测试单「【测试】示例政策_06」已建：{_MD}6；已删除，回读确认记录不存在。"),
    (r.TestOrder("【测试】示例政策_07", True, _MD + "7", False, "无删除权限"),
     f"测试单「【测试】示例政策_07」已建：{_MD}7；删除未成功（无删除权限），单据保留新建状态，由人工处理。"),
    (r.TestOrder("【测试】示例政策_08", True, _MD + "8"),
     f"测试单「【测试】示例政策_08」已建：{_MD}8；测试单请人工删除（机器人不删除，台账记待人工删除）。"),
    (r.NotApproved("新写部分不含「同意」"), f"{_AT} 收到回复，未判为同意，未建单：新写部分不含「同意」"),
    (r.ReadFailing("2030-01-01 00:00"), "收信邮箱自 2030-01-01 00:00（UTC）起连续读取失败已超过 1 小时，恢复后再提示。"),
    (r.ReadRecovered("2030-01-01 00:00", "2030-01-01 02:10"),
     "收信邮箱读取已恢复（2030-01-01 00:00 至 2030-01-01 02:10，UTC）。"),
    (r.UidValidityChanged(), "收信邮箱编号有效期已变化，已只读重建头部索引。"),
    (r.ParseLimitExceeded("2030-01-01"), "2030-01-01（UTC）解析次数已达当日上限 30 次，今日其余申请暂不解析。"),
]


@pytest.mark.parametrize("event, expected", CASES, ids=[type(e).__name__ + str(i) for i, (e, _) in enumerate(CASES)])
def test_snapshot_and_mentions(event, expected):
    rep, sent = _reporter()
    assert rep.report(event) == "sent"
    assert sent == [expected]
    assert ("<at " in sent[0]) == isinstance(event, (r.ResultUnknown, r.WrongWriteHalt, r.Created, r.Unbuilt,
                                                       r.NotApproved))


def test_drill_report_markdown_snapshot_not_sent():
    rep, sent = _reporter()
    report = r.DrillReport(
        "区域甲", "同意\nFrom: 合成者 <a@example.test>",
        (r.ItemValues("示例政策_01", (("活动周期", "2030-01-01 至 2030-01-31"), ("政策内容", "充 40 天送 20 天|备注")),
                      (("同名查重", "平台无同名"),), True),
         r.ItemValues("示例政策_02", (("活动周期", "未确定"),), (), False, "字段不全")),
        attachments_unresolved=True)
    assert rep.drill_report(report) == "\n".join([
        "# 演练报告（演练，未写入）", "", "- 国家：区域甲", "- 附件未解析", "",
        "## 回复新写部分", "", "同意\n[已脱敏]", "",
        "## 政策 1：示例政策_01", "", "- 判定：可建", "", "| 字段 | 拟写入值 |", "| --- | --- |",
        "| 活动周期 | 2030-01-01 至 2030-01-31 |", "| 政策内容 | 充 40 天送 20 天｜备注 |", "",
        "只读核对：", "", "- 同名查重：平台无同名", "",
        "## 政策 2：示例政策_02", "", "- 判定：不建：字段不全", "", "| 字段 | 拟写入值 |", "| --- | --- |",
        "| 活动周期 | 未确定 |", "",
    ])
    assert sent == []


def test_drill_run_sends_only_one_summary():
    rep, sent = _reporter()
    reports = [rep.drill_report(r.DrillReport("区域甲", "同意", (r.ItemValues(f"示例政策_{i}", ()),)))
               for i in range(5)]
    assert all(reports)
    rep.report(SUMMARY)
    assert len(sent) == 1 and sent[0].startswith("演练汇总")


def test_full_credential_blocked(caplog):
    # 应判红：凭据完整值混进不经遮盖的链接里，出口比对必须拦下原文；审核 #6 起改发去掉链接、带记录指纹的降级消息，
    # 降级消息同样不含该值，日志也不含。
    rep, sent = _reporter()
    event = r.Created((r.CreatedItem("示例政策", _MD + "1?t=" + _SECRET, "rid-1"),))
    assert rep.report(event) == "sent"
    assert _SECRET not in sent[-1] and r.fingerprint("rid-1") in sent[-1] and sent[-1].startswith(_AT)
    assert "report_outlet_degraded kind=Created" in caplog.text and _SECRET not in caplog.text
    # 来自申请的文字里出现同一值时先被遮盖，不外泄。
    assert rep.report(r.Unbuilt((r.UnbuiltItem("示例政策", "字段不全"),), reply="同意 " + _SECRET)) == "sent"
    assert _SECRET not in sent[-1] and "[已脱敏]" in sent[-1]
    assert _SECRET not in rep.drill_report(r.DrillReport("区域甲", _SECRET, ()))
    # 对照：只含片段不拦。
    assert rep.report(r.Created((r.CreatedItem("示例政策", _MD + "1?t=" + _SECRET[:8]),))) == "sent"


def test_registered_sensitive_value_is_redacted_not_blocked():
    rep, sent = _reporter(sensitive_values=("登记私有值ABCDEF",))
    assert rep.report(r.NotApproved("x")) == "sent"
    rep.report(r.Unbuilt((r.UnbuiltItem("示例", "原因"),), reply="同意，登记私有值ABCDEF"))
    assert "登记私有值ABCDEF" not in sent[-1] and "[已脱敏]" in sent[-1]


def test_send_exception_after_handoff_is_unknown_and_not_retried():
    calls = []

    def boom(text):
        calls.append(text)
        raise TimeoutError

    rep = r.Reporter(boom, _OWNER, Config({}))
    assert rep.report(r.ResultUnknown("存档")) == "unknown"
    assert len(calls) == 1


def test_send_proven_not_delivered_is_failed():
    def refuse(text):
        raise r.NotDelivered

    assert r.Reporter(refuse, _OWNER, Config({})).report(r.NotApproved("x")) == "failed"


def test_test_order_date_shift_line():
    rep, sent = _reporter()
    rep.report(r.TestOrder("【测试】示例政策_08", True, _MD + "8", True, shift_days=30,
                           original_start="2030-01-01", original_end="2030-01-31"))
    assert sent == [f"测试单「【测试】示例政策_08」已建：{_MD}8；已删除，回读确认记录不存在。\n"
                    "测试单：日期整体平移 30 天（原始 2030-01-01–2030-01-31）"]


def test_adjustments_listed_and_omitted_when_empty():
    rep, sent = _reporter()
    items = (r.CreatedItem("示例政策_09", _MD + "9"),)
    rep.report(r.Created(items, adjustments=("互斥组按默认填是", "开始日期早于今日，按今日")))
    rep.report(r.Created(items, adjustments=()))
    assert sent[0] == (f"{_AT} 已建单 1 条（新建状态，待人工提交）：\n- 示例政策_09：{_MD}9\n"
                       "自动调整：\n- 互斥组按默认填是\n- 开始日期早于今日，按今日")
    assert "自动调整" not in sent[1]
    md = rep.drill_report(r.DrillReport("区域甲", "同意", (), adjustments=("互斥组按默认填是",)))
    assert "自动调整：\n- 互斥组按默认填是" in md


_HEADER_REASON = "From: 合成姓名 <someone@example.test>"


def test_free_text_fields_are_redacted():
    rep, sent = _reporter()
    events = [
        r.Unbuilt((r.UnbuiltItem("示例政策", _HEADER_REASON),)),
        r.Unbuilt((r.UnbuiltItem("示例政策", "请联系 someone@example.test"),),
                  fields=(("请联系 someone@example.test", "x"),)),
        r.ResultUnknown("建单", "示例政策", detail=_HEADER_REASON),
        r.WrongWriteHalt("示例政策", _MD + "1", (_HEADER_REASON,)),
        r.TestOrder("示例政策", False, reason=_HEADER_REASON),
        r.TestOrder("示例政策", True, _MD + "1", False, _HEADER_REASON),
        r.NotApproved(_HEADER_REASON),
        replace(SUMMARY, by_country=((_HEADER_REASON, 1, 2),), by_combo=((_HEADER_REASON, "x@example.test", 1, 1),)),
    ]
    for event in events:
        assert rep.report(event) == "sent"
    for text in sent:
        assert "someone@example.test" not in text and "合成姓名" not in text and "x@example.test" not in text


def test_block_reasons_only_fixed_categories():
    rep, sent = _reporter()
    rep.report(replace(SUMMARY, block_reasons=(("组合未验证", 2), ("某人 someone@example.test 说不行", 1),
                                               ("自由原因", 3))))
    assert "- 组合未验证：2 条\n- 其他（见单封报告）：4 条" in sent[0]
    assert "someone" not in sent[0] and "自由原因" not in sent[0]


def test_created_shows_reply_redacted():
    rep, sent = _reporter()
    rep.report(r.Created((r.CreatedItem("示例政策", _MD + "1"),), reply="同意，但提交前请核对价格\n" + _HEADER_REASON))
    assert sent[0].endswith("回复新写部分：同意，但提交前请核对价格\n[已脱敏]")


def test_reporter_requires_config_and_builds_guard():
    with pytest.raises(TypeError):
        r.Reporter(Sent(), _OWNER)
    with pytest.raises(ValueError):
        r.Reporter(Sent(), _OWNER, None)
    sent = Sent()
    rep = r.Reporter(sent, _OWNER, Config({}), sensitive_values=("会话值-ABCDEFGHIJ",))
    assert rep.guard.blocked(_MD + "会话值-ABCDEFGHIJ")
    assert rep.report(r.Created((r.CreatedItem("示例", _MD + "会话值-ABCDEFGHIJ"),))) == "sent"
    assert "会话值-ABCDEFGHIJ" not in sent[-1]


def test_angle_brackets_escaped_no_injected_mention():
    rep, sent = _reporter()
    rep.report(r.NotApproved('<at user_id="all">所有人</at>'))
    rep.report(r.Created((r.CreatedItem('<at user_id="ou_x">某人</at>', _MD + "1"),)))
    for text in sent:
        # 两类事件按 6.5 都 @ 配置负责人：只允许开头这一处真 @，申请来源的 <at> 一律转义。
        assert text.startswith(_AT + " ") and text.count("<at") == 1 and "&lt;at" in text


# ---- S-1-4 补：6.5 的 @ 表逐行核对（每行一条） ----

def _mentioned(event):
    rep, sent = _reporter()
    assert rep.report(event) == "sent"
    return sent[0].startswith(_AT + " ")


def test_at_65_batch_result_live_created():
    assert _mentioned(r.Created((r.CreatedItem("示例政策", _MD + "1"),)))


def test_at_65_batch_result_live_unbuilt():
    assert _mentioned(r.Unbuilt((r.UnbuiltItem("示例政策", "组合未验证"),)))


def test_at_65_drill_report_not_mentioned():
    assert not _mentioned(SUMMARY)


def test_at_65_test_order_result_not_mentioned():
    assert not _mentioned(r.TestOrder("【测试】示例政策", True, _MD + "1", True))
    assert not _mentioned(r.TestOrder("【测试】示例政策", False, reason="合成原因"))
    assert not _mentioned(r.Unbuilt((r.UnbuiltItem("【测试】示例政策", "组合未验证"),), notify=False))


def test_at_65_reply_unprocessable():
    assert _mentioned(r.NotApproved("新写部分切不准"))
    assert _mentioned(r.Unbuilt((r.UnbuiltItem("整封", "找不到所回复的收件箱申请邮件"),)))


def test_at_65_archive_failed_or_unknown():
    assert _mentioned(r.Unbuilt((r.UnbuiltItem("示例政策", "存档失败，本批不建"),)))
    assert _mentioned(r.ResultUnknown("存档", detail="本批不建，不重做"))


def test_at_65_create_result_unknown():
    assert _mentioned(r.ResultUnknown("建单", "示例政策"))


def test_at_65_wrong_write_halt():
    assert _mentioned(r.WrongWriteHalt("示例政策", _MD + "1", ("活动周期",)))


@pytest.mark.parametrize("event", [
    r.ParseLimitExceeded("2030-01-01"), r.ReadFailing("2030-01-01 00:00"),
    r.ReadRecovered("2030-01-01 00:00", "2030-01-01 02:00"), r.UidValidityChanged(), r.UidValidityChanged(False)])
def test_at_65_runtime_hints_not_mentioned(event):
    assert not _mentioned(event)


def test_at_65_created_lists_adjustments():
    rep, sent = _reporter()
    rep.report(r.Created((r.CreatedItem("示例政策", _MD + "1"),), adjustments=("互斥组按默认填是",)))
    assert "自动调整：\n- 互斥组按默认填是" in sent[0]
