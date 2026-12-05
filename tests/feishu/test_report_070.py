"""0.7.0（Trace #251，S-1-3）群汇报：测试单人工删除文案、未建单分组、手机号与长编号遮盖与截断、
出口比对降级时的群内提示与日志原因类别。合成数据。"""

import logging

from qianshu.config import Config
from qianshu.feishu import report as r

_SECRET = "合成凭据值-ZYXWVUTSRQ"
_OWNER = ("ou_synthetic", "配置负责人")
_AT = '<at user_id="ou_synthetic">配置负责人</at>'
_MD = "https://" + "mingdao.example" + "/row/"
PHONE = "13812345678"
INTL = "+234 803 123 4567"
CARD = "8201-2345-6789"
CUSTOMER = "CUST1234567"


class Sent(list):
    def __call__(self, text):
        self.append(text)


def _reporter():
    sent = Sent()
    return r.Reporter(sent, _OWNER, Config({"MINGDAO_PASSWORD": _SECRET})), sent


# ---- 测试单：请人工删除（G699） ----

def test_test_order_built_says_manual_delete_without_mention():
    rep, sent = _reporter()
    assert rep.report(r.TestOrder("【测试】示例政策", True, _MD + "1", record_id="rid")) == "sent"
    [text] = sent
    assert "测试单请人工删除" in text and "【测试】示例政策" in text
    assert "<at " not in text and "尚未删除" not in text


# ---- 未建单按原因归类分组 ----

def test_unbuilt_grouped_by_reason_category_in_fixed_order():
    rep, sent = _reporter()
    rep.report(r.Unbuilt((r.UnbuiltItem("甲", "平台已有同名记录"), r.UnbuiltItem("乙", "公司不确定：需申请人补充"),
                          r.UnbuiltItem("丙", "缺标签：需配置人先建"), r.UnbuiltItem("丁", "存档失败，本批不建"),
                          r.UnbuiltItem("戊", "互斥组须为是，交人工确认"), r.UnbuiltItem("己", "平台已有同标签政策：需人工确认是否重复"))))
    assert sent == [f"{_AT} 未建单 6 条：\n"
                    "【需申请人补充】\n- 乙：公司不确定：需申请人补充\n"
                    "【需配置人先建】\n- 丙：缺标签：需配置人先建\n"
                    "【规则不放行，转人工】\n- 戊：互斥组须为是，交人工确认\n"
                    "【需人工核对】\n- 甲：平台已有同名记录\n- 己：平台已有同标签政策：需人工确认是否重复\n"
                    "【运行异常，请守望者核对】\n- 丁：存档失败，本批不建"]


def test_unbuilt_unregistered_reason_grouped_as_other():
    rep, sent = _reporter()
    rep.report(r.Unbuilt((r.UnbuiltItem("甲", "合成的未登记原因"),)))
    assert "【其他】\n- 甲：合成的未登记原因" in sent[0]


# ---- 遮盖手机号与长编号、截断 ----

def test_mask_numbers_keeps_dates_and_short_numbers():
    text = (f"同意，请致电 {PHONE} 或 {INTL}，卡号 {CARD}，客户号 {CUSTOMER}，(0803) 123 4567；"
            "开始日期 2026-12-04 至 2026/12/31，2026年1月5日；价格 15000，30 天，DTT_NOVA_30，X5")
    masked = r.mask_numbers(text)
    for value in (PHONE, INTL, CARD, CUSTOMER, "1234567", "0803", "123 4567"):
        assert value not in masked
    for kept in ("2026-12-04", "2026/12/31", "2026年1月5日", "15000", "30 天", "DTT_NOVA_30", "X5"):
        assert kept in masked
    assert masked.count(r.NUMBER_MASK) == 5


def test_reply_is_masked_and_truncated_in_created_and_unbuilt():
    rep, sent = _reporter()
    reply = f"同意，有问题打 {PHONE}，客户号 {CUSTOMER}。" + "补充说明" * 200
    rep.report(r.Created((r.CreatedItem("示例政策", _MD + "1"),), reply=reply, approved=True))
    rep.report(r.Unbuilt((r.UnbuiltItem("示例政策", "平台已有同名记录"),), reply=reply, approved=True,
                         fields=(("联系人电话", PHONE),)))
    for text in sent:
        assert PHONE not in text and CUSTOMER not in text and r.NUMBER_MASK in text
        tail = text.split("回复新写部分：", 1)[1]
        assert tail.endswith(r.TRUNCATED) and len(tail) <= r.REPLY_LIMIT + len(r.TRUNCATED)
        assert "邮件审批：已判同意" in text


def test_model_fill_adjustments_masked_and_truncated():
    rep, sent = _reporter()
    long_basis = "依据：" + "原文引用" * 100
    adjustments = (f"用户标签：合成标签（依据：申请原文写客户号 {CUSTOMER}、电话 {PHONE}）",
                   "开始日期：2026-12-04（依据：同公司历史政策取值）",
                   f"节目包：合成包（{long_basis}）")
    rep.report(r.Created((r.CreatedItem("示例政策", _MD + "1"),), adjustments=adjustments))
    rep.report(r.TestOrder("【测试】示例政策", True, _MD + "2", adjustments=adjustments))
    for text in sent:
        assert PHONE not in text and CUSTOMER not in text
        assert "开始日期：2026-12-04（依据：同公司历史政策取值）" in text
        lines = text.split("自动调整：\n", 1)[1].split("\n")
        assert lines[2].endswith(r.TRUNCATED) and all(len(line) <= 2 + r.LINE_LIMIT + len(r.TRUNCATED) for line in lines)


def test_drill_private_report_not_truncated():
    # 演练单封报告写私有目录，不走群汇报的号码遮盖与截断。
    rep, _ = _reporter()
    md = rep.drill_report(r.DrillReport("区域甲", "同意", (), adjustments=("合成" * 200,)))
    assert "合成" * 200 in md


# ---- report_outlet_degraded：群里加提示，日志写原因类别 ----

def test_degraded_created_adds_hint_and_logs_reason(caplog):
    rep, sent = _reporter()
    caplog.set_level(logging.WARNING)
    event = r.Created((r.CreatedItem("示例政策", _MD + "1", "rid-1"),),
                      archive_url="https://" + "docs.example/doc?t=" + _SECRET)
    assert rep.report(event) == "sent"
    [text] = sent
    assert _SECRET not in text and text.startswith(_AT)
    assert text.endswith(r.DEGRADED_NOTE) and "存档链接" in r.DEGRADED_NOTE and "日志" in r.DEGRADED_NOTE
    assert r.OMITTED_ARCHIVE in text and r.fingerprint("rid-1") in text
    assert "report_outlet_degraded kind=Created reason=credential_in_link fields=archive_url" in caplog.text
    assert _SECRET not in caplog.text


def test_degraded_wrong_write_and_test_order_hint(caplog):
    rep, sent = _reporter()
    caplog.set_level(logging.WARNING)
    rep.report(r.WrongWriteHalt("示例政策", _MD + _SECRET, ("活动周期",), record_id="rid-2"))
    rep.report(r.TestOrder("【测试】示例政策", True, _MD + _SECRET, record_id="rid-3"))
    assert len(sent) == 2 and all(text.endswith(r.DEGRADED_NOTE) and _SECRET not in text for text in sent)
    assert "测试单请人工删除" in sent[1]
    assert caplog.text.count("reason=credential_in_link fields=url") == 2


def test_not_degraded_has_no_hint():
    rep, sent = _reporter()
    rep.report(r.Created((r.CreatedItem("示例政策", _MD + "1"),), archive_url="https://" + "docs.example/doc"))
    assert r.DEGRADED_NOTE not in sent[0]
