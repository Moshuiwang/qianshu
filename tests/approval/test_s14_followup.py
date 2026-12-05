"""S-1-4 送审前补充（合成数据，不连任何真实系统）：
1. 「自动调整」进群汇报（R7：没写互斥组时列「互斥组按默认填是」）；
2. @ 配置负责人按产品文档 6.5 的表逐行（主路事件 → 群消息）；
3. 存档内容只含五列值，不含邮件头、显示名、邮箱地址；「政策内容」夹带邮箱地址须被遮盖（G648）。
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from approval_fakes import T0
from e2e_fakes import CONFIGURATOR, E2E, Spec

from qianshu.approval.flow import _item_from_ledger, _item_json
from qianshu.approval.ports import PlanItem
from qianshu.approval.redact import redact
from qianshu.config import Config
from qianshu.feishu import archive as A

FUTURE = dict(start="2026-12-20", end="2027-01-20")
AT = f'<at user_id="{CONFIGURATOR[0]}">'


@pytest.fixture
def e2e(tmp_path):
    world = E2E(tmp_path)
    yield world
    world.ledger.close()


def _only(world, needle):
    [message] = world.messages(needle)
    return message


# ---------------------------------------------------------------- 1. 自动调整

def test_live_created_report_lists_default_mutual_exclusion(e2e):
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])   # 正文没写互斥组
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    message = _only(e2e, "已建单 1 条")
    assert "自动调整：\n- 互斥组按默认填是" in message


def test_live_stated_mutual_exclusion_lists_no_default(e2e):
    e2e.application("<a1@example.org>", [Spec("XA_gold", mutex="是", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    assert "互斥组按默认填是" not in _only(e2e, "已建单 1 条")


def test_test_order_report_lists_default_mutual_exclusion(e2e):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.application("<a1@example.org>", [Spec("XA_gold")])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    created = [m for m in e2e.messages("测试单「【测试】XA_gold」已建") if "测试单请人工删除" in m]
    assert len(created) == 1 and "自动调整：\n- 互斥组按默认填是" in created[0]


def test_adjustments_survive_ledger_restart_roundtrip():
    item = PlanItem(key="0", name="XA_gold", country="甲国", policy_type=None, benefit_type=None, values={},
                    buildable=True, adjustments=("互斥组按默认填是",))
    row = {"item_key": "0", "name": "XA_gold", "item_json": _item_json(item)}
    assert _item_from_ledger(row).adjustments == ("互斥组按默认填是",)


# ---------------------------------------------------------------- 2. 6.5 @ 表逐行

def test_65_live_batch_result_created_and_unbuilt_mention(e2e):
    e2e.flow.missing.add("乙国")
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.application("<a2@example.org>", [Spec("XB_gold", country="乙国", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.mail.reply("<r2@example.com>", "<a2@example.org>")
    e2e.run()
    assert _only(e2e, "已建单 1 条").startswith(AT)
    assert _only(e2e, "XB_gold：本公司缺该类型历史政策").startswith(AT)


def test_65_drill_summary_not_mentioned(e2e):
    e2e.mode, e2e.live_since = "dryrun", None
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    e2e.run()
    [summary] = e2e.sent
    assert summary.startswith("演练汇总") and "<at " not in summary


def test_65_test_order_results_not_mentioned(e2e):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.application("<a1@example.org>", [Spec("XA_gold"), Spec("XA_silver")])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    for needle in ("测试档每次至多建 1 张", "测试单请人工删除"):   # 0.7.0（G699）
        assert "<at " not in _only(e2e, needle)


@pytest.mark.parametrize("mode", ["test", "live"])
def test_65_reply_unprocessable_mentions(e2e, mode):
    if mode == "test":
        e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.mail.reply("<r1@example.com>", "<missing@example.org>")   # 对应不上收件箱邮件
    e2e.run()
    assert _only(e2e, "找不到所回复的收件箱申请邮件").startswith(AT)


def test_65_reply_not_approved_mentions(e2e):
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", "暂不同意")  # G673：「同意，但…」改判同意
    e2e.run()
    assert _only(e2e, "未判为同意").startswith(AT)


@pytest.mark.parametrize("mode", ["test", "live"])
@pytest.mark.parametrize("result", [A.Failed("prepare", "material"), A.Unknown("create", "unconfirmed")])
def test_65_archive_failed_or_unknown_mentions(e2e, mode, result):
    if mode == "test":
        e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.publish.result = result
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    messages = e2e.messages("存档")
    assert messages and all(message.startswith(AT) for message in messages)
    assert e2e.flow.count("create") == 0


def test_65_create_result_unknown_and_wrong_write_mention(e2e):
    e2e.flow.corrupt = {"c_end"}
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    assert _only(e2e, "回读与写入不一致").startswith(AT)


def test_65_runtime_hints_not_mentioned(e2e):
    from datetime import UTC, datetime

    from qianshu.approval.ports import DailyParseLimit, MailboxRebuilt, ReadFailing, ReadRecovered

    adapter = e2e.engine().reporter   # 与主路同一个 ReportAdapter（正式档）
    moment = datetime(2030, 1, 1, tzinfo=UTC)
    for event in (DailyParseLimit("2030-01-01", 30), ReadFailing(moment), ReadRecovered(moment, moment),
                  MailboxRebuilt("收件箱")):
        adapter.report(event)
    assert len(e2e.sent) == 4 and all("<at " not in text for text in e2e.sent)


# ---------------------------------------------------------------- 3. 存档内容（G648）

class _Stub:
    """飞书文档接口替身：记录写入，不连真实系统。"""

    def __init__(self):
        self.writes = []
        self.permission = {}

    def request(self, method, path, *, query, body):
        if path.endswith("get_node"):
            return {"node": {"obj_token": "Target", "obj_type": "docx"}}
        if method == "GET" and not path.endswith("/public"):
            return {"document": {"document_id": path.split("/")[-1]}}
        if method == "GET":
            return {"permission_public": self.permission}
        if method == "PATCH":
            self.permission = body
            return {}
        if path.endswith("/children"):
            self.writes.append((path.split("/")[-4], body))
            return {"children": [{"block_id": f"b{i}"} for i in range(len(body["children"]))]}
        self.writes.append(("create", body))
        return {"document": {"document_id": "Created"}}

    def detail_text(self):
        return [run["text_run"]["content"] for stage, body in self.writes if stage == "Created"
                for child in body["children"] for run in child["text"]["elements"]]


FORWARD = ("---------- 转发的邮件 ----------\n"
           "发件人：合成转发人甲 <forwarder.synthetic@example.org>\n"
           "收件人：合成收件人乙 <receiver.synthetic@example.org>\n"
           "主题：合成申请主题\n\n")
LEAK = "leak.synthetic@example.org"


def _archive_world(e2e, policy_content):
    stub = _Stub()
    config = Config({**e2e.config, A._ROUTES["定向政策"]: "https://feishu.cn/wiki/Node",
                     A._ROUTES["公开政策"]: "https://feishu.cn/docx/Public", A._SHARE: "anyone_readable"})

    def publish(batch, test, *, config=None, transport=None, sensitive_values=()):
        e2e.publish.calls.append((batch, test))
        return A.publish(batch, test, config=cfg, transport=stub, sensitive_values=sensitive_values)

    cfg = config
    e2e.publish = publish
    e2e.publish.calls = []
    text = (FORWARD + "合成申请\n政策 1\n活动周期：2026-12-20 至 2027-01-20\n每个标签的用户数：100\n"
            f"政策内容：{policy_content}\n使用场景：合成场景\n标签名称：XA_gold\n")
    e2e.pipeline.specs[redact(text)] = [Spec("XA_gold", **FUTURE)]
    e2e.mail.application("<a1@example.org>", text)
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    return stub


def test_g648_archive_holds_only_five_column_values(e2e):
    stub = _archive_world(e2e, "充值 30 天送 3 天")
    lines = stub.detail_text()
    assert lines, "存档未写入"
    labels = [line.split("　", 1)[0] for line in lines]
    values = [line.split("　", 1)[1] for line in lines]
    assert [label.rsplit(" · ", 1)[1] for label in labels] == list(A._FIELDS)
    assert values == ["2026-12-20 至 2027-01-20", "100", "充值 30 天送 3 天", "合成场景", "XA_gold"]
    document = "\n".join(lines)
    for forbidden in ("发件人", "收件人", "主题", "转发", "合成转发人甲", "合成收件人乙", "@",
                      "forwarder.synthetic", "receiver.synthetic"):
        assert forbidden not in document
    assert e2e.flow.count("create") == 1


def test_g648_red_input_address_inside_policy_content_is_masked(e2e):
    """喂红：「政策内容」列夹带邮箱地址 → 存档里只见遮盖占位，地址任何部分都不出现。"""
    stub = _archive_world(e2e, f"充值 30 天送 3 天，问题请联系 {LEAK}")
    document = "\n".join(stub.detail_text())
    if document:
        assert LEAK not in document and "leak.synthetic" not in document and "@" not in document
        assert "充值 30 天送 3 天" in document
        assert "[已脱敏]" in document or "[邮箱已遮盖]" in document
    else:
        # 存档没写成即本批不建并 @ 配置负责人交人工。
        assert e2e.flow.count("create") == 0 and all(m.startswith(AT) for m in e2e.messages("存档"))
