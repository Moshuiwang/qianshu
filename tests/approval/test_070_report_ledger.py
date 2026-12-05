"""0.7.0（Trace #251，S-1-3）主路：测试单改人工删除（G699）、带附件申请不外带粘贴了原文的新写部分。合成数据。"""

import pytest
from approval_fakes import T0, World, item

from qianshu.approval import ledger as ledger_module
from qianshu.approval.flow import MANUAL_DELETE
from qianshu.approval.ports import TEST_PREFIX, Built, Mismatch, NotBuilt, TestDeleteResult, Unknown
from qianshu.mail.imap import MailError


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _app(world, n, reply="同意", body="申请正文：合成政策一条"):
    world.mail.application(f"<app{n}@example.org>", text=body)
    world.mail.reply(f"<rep{n}@example.com>", f"<app{n}@example.org>", reply)


def test_schema_version_unchanged():
    assert ledger_module.SCHEMA_VERSION == 5


def test_test_mode_never_calls_delete_and_ledger_says_manual_delete(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.items = [item("1", "甲国-一")]
    _app(world, 1)
    world.run(times=3)
    assert world.mingdao.count("create") == 1 and world.mingdao.count("readback") == 1
    assert world.mingdao.count("delete") == 0
    assert world.reporter.of(TestDeleteResult) == []
    [row] = world.ledger.sends()
    assert row["status"] == MANUAL_DELETE == "manual_delete" and row["test"] == 1
    assert row["name"] == TEST_PREFIX + "甲国-一"
    [built] = world.reporter.of(Built)
    assert built.test and built.name.startswith(TEST_PREFIX)


@pytest.mark.parametrize("readback, status", [(Mismatch(("gift_days",)), "pending_guardian"),
                                              (Unknown("合成"), "pending_guardian")])
def test_test_mode_mismatch_still_pending_guardian_and_stops(world, readback, status):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mingdao.readback_result = readback
    _app(world, 1)
    world.run(times=2)
    assert world.mingdao.count("delete") == 0 and world.ledger.stop_active() is not None
    assert [r["status"] for r in world.ledger.sends()] == [status]


def test_live_mode_status_unchanged(world):
    _app(world, 1)
    world.run()
    assert [r["status"] for r in world.ledger.sends()] == ["match"]
    assert world.mingdao.count("delete") == 0


# ---- 060 P2 隐私项：带附件申请提前返回时跳过了原文比对 ----

BODY = "申请正文：合成政策一条\n客户联系人合成甲，合成电话一二三四五六七八\n"


def test_attachment_stop_withholds_reply_that_pastes_application(world):
    world.mail.attachments_by_mid["<app1@example.org>"] = [("image/jpeg", 400_000)]
    _app(world, 1, reply="同意\n客户联系人合成甲，合成电话一二三四五六七八", body=BODY)
    world.run()
    [event] = world.reporter.of(NotBuilt)
    assert event.reasons[0][1] == "申请含附件 / 图片未解析，交人工"
    assert event.authored == ""                       # 不附新写部分，仍按已判同意汇报
    assert world.parser.calls == [] and world.mingdao.count("create") == 0


def test_attachment_stop_keeps_clean_reply(world):
    world.mail.attachments_by_mid["<app1@example.org>"] = [("application/pdf", 50_000)]
    _app(world, 1, reply="同意，请核对价格", body=BODY)
    world.run()
    [event] = world.reporter.of(NotBuilt)
    assert event.authored == "同意，请核对价格"


def test_attachment_stop_withholds_reply_when_body_unreadable(world):
    world.mail.attachments_by_mid["<app1@example.org>"] = [("application/pdf", 50_000)]
    world.mail.broken["<app1@example.org>"] = MailError("合成读不出")
    _app(world, 1, reply="同意，请核对价格", body=BODY)
    world.run()
    [event] = world.reporter.of(NotBuilt)
    assert event.reasons[0][1] == "申请含附件 / 图片未解析，交人工" and event.authored == ""
