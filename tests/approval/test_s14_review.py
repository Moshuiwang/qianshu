"""S-1-4 审核修复（astra 7 项 + Fable 追加）。合成数据，不连任何真实系统；每项先在 318c648 上判红。"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from threading import Event

import pytest
from approval_fakes import T0
from e2e_fakes import COOKIE, CONFIGURATOR, E2E, Spec

from qianshu.approval import service as S
from qianshu.approval.adapters import ArchiveAdapter, ReportAdapter, record_url_factory
from qianshu.approval.ports import RoundsFailing, RoundsRecovered, StopWrite
from qianshu.config import Config
from qianshu.feishu import report as R
from qianshu.feishu.report import Reporter

FUTURE = dict(start="2026-12-20", end="2027-01-20")
AT = f'<at user_id="{CONFIGURATOR[0]}">'


@pytest.fixture
def e2e(tmp_path):
    world = E2E(tmp_path)
    yield world
    world.ledger.close()


def _live(e2e, *specs, reply="同意"):
    e2e.application("<a1@example.org>", list(specs))
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", reply)


# ---------------------------------------------------------------- 1. R8：用现查标签日期重判（真实校验器）

def test_r8_real_validator_tag_valid_builds(e2e):
    e2e.pipeline.real_validate = True
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run()
    assert e2e.flow.count("create") == 1
    assert e2e.messages("已建单 1 条")


def test_r8_real_validator_tag_expired_not_built(e2e):
    e2e.pipeline.real_validate = True
    e2e.flow.tag_end = "2027-01-01"            # 标签截止日早于政策结束日
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run()
    assert e2e.flow.count("create") == 0
    assert e2e.messages("XA_gold：")          # 现查标签判 R8 不建，逐条公告


def test_r8_real_validator_without_live_tag_date_stays_blocked(e2e):
    e2e.pipeline.real_validate = True
    e2e.flow.tag_lookup = lambda lk, ctx, names, end: ("[]", ((names[0], "2026-01-01 08:00:00"),))   # 现查不给日期
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run()
    assert e2e.flow.count("create") == 0
    assert e2e.messages("R8 标签结束日期查不到")      # 0.6.3 F1：改由明道云侧拦下，原因带 R8


# ---------------------------------------------------------------- 2. 测试单：先定最终日期，再查资费与标签

def test_test_mode_tariff_checked_on_shifted_start(e2e):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.flow.tariff_until = "2026-06-30"       # 原开始日 2026-06-01 有效，今天已失效
    _live(e2e, Spec("XA_gold"))
    e2e.run()
    today = e2e.clock().date().isoformat()
    assert e2e.flow.tariff_dates == [today]
    assert e2e.flow.count("create") == 0 and e2e.publish.calls == []
    assert e2e.messages("资费")


def test_test_mode_tag_r8_on_shifted_end(e2e):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    _live(e2e, Spec("XA_gold"))
    e2e.run()
    # 0.6.4.1（G690）：测试档以平移后的开始日现查标签（过期判定），结束日按标签结束日截断。
    assert e2e.flow.tag_ends == [e2e.clock().date().isoformat()]
    assert e2e.flow.count("create") == 1


def test_g690_test_mode_caps_end_to_tag_end_and_builds(e2e):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    cap = (e2e.clock().date() + timedelta(days=10)).isoformat()
    e2e.flow.tag_end = cap                      # 平移后结束日（今天 + 29）晚于标签结束日
    _live(e2e, Spec("XA_gold"))
    e2e.run()
    [create] = [c for c in e2e.flow.calls if c[0] == "create"]
    assert create[2]["c_end"] == cap            # 写入截断后的结束日
    assert e2e.flow.count("readback") == 1 and not e2e.messages("停写")
    assert e2e.messages(f"测试档平移后按 R8 截至标签结束日 {cap}")
    assert not e2e.messages("R8 标签结束日期早于政策结束")


def test_g690_test_mode_expired_tag_not_built(e2e):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.flow.tag_end = (e2e.clock().date() - timedelta(days=1)).isoformat()
    _live(e2e, Spec("XA_gold"))
    e2e.run()
    assert e2e.flow.count("create") == 0
    assert e2e.messages("测试档：标签已过期")


def test_g690_live_mode_still_blocks_r8(e2e):
    e2e.flow.tag_end = "2027-01-01"             # 同样的标签早于政策结束：正式档照旧按 R8 拦下
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run()
    assert e2e.flow.count("create") == 0
    assert e2e.messages("R8 标签结束日期早于政策结束")


@pytest.mark.parametrize("reason", ["R8 标签结束日期早于政策结束", "R8 标签结束日期查不到", "测试档：标签已过期"])
def test_g690_r8_reasons_need_configurer(reason):
    from qianshu.approval.ports import NEEDS_CONFIGURER, reason_category
    assert reason_category(reason) == NEEDS_CONFIGURER


# ---------------------------------------------------------------- 4. 存档五列：0.6.4.2（G693）续行并入、取不到时降级

def _compose(batch, test=False):
    from qianshu.feishu.archive import _compose
    return _compose(batch, Config({}), (COOKIE,), "【测试】" if test else "")


def test_archive_multiline_column_merges_into_previous(e2e):
    """原「多行即整批失败」改为：续行并入上一列，照常存档、建单。"""
    text = ("合成申请\n政策 1\n活动周期：2026-12-20 至 2027-01-20\n每个标签的用户数：100\n"
            "政策内容：充值 30 天送 3 天\n仅限首次充值\n使用场景：合成场景\n标签名称：XA_gold\n")
    e2e.pipeline.specs[text] = [Spec("XA_gold", **FUTURE)]
    e2e.mail.application("<a1@example.org>", text)
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    [(batch, _)] = e2e.publish.calls
    [policy] = batch.policies
    quote = policy.groups[0]["政策内容"]
    assert quote.text == "充值 30 天送 3 天\n仅限首次充值" and text.startswith(quote.text, quote.start)
    assert policy.derived is False
    _, blocks, _ = _compose(batch)
    assert any("政策内容　充值 30 天送 3 天 仅限首次充值" in block for block in blocks)
    assert e2e.flow.count("create") == 1 and not e2e.messages("存档失败")


def test_archive_trailing_line_after_last_column_merges(e2e):
    text = ("合成申请\n政策 1\n活动周期：2026-12-20 至 2027-01-20\n每个标签的用户数：100\n"
            "政策内容：充值 30 天送 3 天\n使用场景：合成场景\n标签名称：XA_gold\n仅限首次充值\n")
    e2e.pipeline.specs[text] = [Spec("XA_gold", **FUTURE)]
    e2e.mail.application("<a1@example.org>", text)
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    [(batch, _)] = e2e.publish.calls
    assert batch.policies[0].groups[0]["标签名称"].text == "XA_gold\n仅限首次充值"
    assert e2e.flow.count("create") == 1 and not e2e.messages("存档失败")


def test_archive_missing_column_filled_see_source(e2e):
    text = ("合成申请\n政策 1\n活动周期：2026-12-20 至 2027-01-20\n"
            "政策内容：充值 30 天送 3 天\n使用场景：合成场景\n标签名称：XA_gold\n")
    e2e.pipeline.specs[text] = [Spec("XA_gold", **FUTURE)]
    e2e.mail.application("<a1@example.org>", text)
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    e2e.run()
    [(batch, _)] = e2e.publish.calls
    [policy] = batch.policies
    assert policy.derived is True and policy.groups[0]["每个标签的用户数"].text == "见原文"
    _, blocks, _ = _compose(batch)
    assert any("本条列值由解析结果填写，请以原文为准" in block for block in blocks)
    assert e2e.flow.count("create") == 1


def _no_span(monkeypatch, **fields):
    import e2e_fakes

    from qianshu.draft import DraftField
    init = e2e_fakes._Draft.__init__

    def patched(self, index, spec, body):
        init(self, index, spec, body)
        self.source_span = None          # 政策主段不在 body 源里（真实邮件复现：6 条全为 None）
        for name, value in fields.items():
            setattr(self, name, DraftField(value=value))
    monkeypatch.setattr(e2e_fakes._Draft, "__init__", patched)


def test_archive_span_none_falls_back_to_parsed_fields(e2e, monkeypatch):
    _no_span(monkeypatch, user_tags=["XA_gold"], policy_name="甲国-合成政策")
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run()
    [(batch, _)] = e2e.publish.calls
    [policy] = batch.policies
    group = policy.groups[0]
    assert policy.derived is True and policy.kind == "定向政策"
    assert group["活动周期"].text == "2026-12-20 至 2027-01-20" and group["活动周期"].start is None
    assert group["标签名称"].text == "XA_gold" and group["政策内容"].text == "甲国-合成政策"
    assert group["每个标签的用户数"].text == "见原文" and group["使用场景"].text == "见原文"
    assert batch.body.startswith("合成申请")                       # 存档正文仍是整封申请原文
    _, blocks, _ = _compose(batch)
    assert all("（本条列值由解析结果填写，请以原文为准）" in block for block in blocks)
    assert e2e.flow.count("create") == 1 and not e2e.messages("存档失败")


def test_archive_fallback_values_still_masked_and_guarded(e2e, monkeypatch):
    """降级填的值照旧过遮盖与出口比对：含登记凭据值时出口比对拦下，不发请求。"""
    from qianshu.feishu import archive as A
    _no_span(monkeypatch, policy_name=f"合成-{COOKIE}", user_scope="联系 someone@example.org")
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run()
    [(batch, _)] = e2e.publish.calls
    _, blocks, _ = _compose(batch)
    assert "someone@example.org" not in "".join(blocks)
    sent = []
    result = A.publish(batch, False, config=Config({}), sensitive_values=(COOKIE,),
                       transport=type("T", (), {"request": lambda *a, **k: sent.append(a)})())
    assert sent == [] and isinstance(result, A.Failed) and result.stage == "prepare"


def test_archive_test_mode_fallback_builds_one_then_manual_delete(e2e, monkeypatch):
    """测试档端到端：存档降级 → 建 1 张【测试】单 → 回读一致 → 待人工删除（0.7.0，G699，主路不删）。"""
    _no_span(monkeypatch, user_tags=["XA_gold"])
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run(times=2)
    [(batch, test)] = e2e.publish.calls
    assert test is True and batch.policies[0].derived is True
    title, _, _ = _compose(batch, test=True)
    assert title.startswith("【测试】")
    creates = [call for call in e2e.flow.calls if call[0] == "create"]
    assert len(creates) == 1 and creates[0][1].startswith("【测试】")
    assert e2e.flow.count("delete") == 0 and len(e2e.flow.records) == 1
    assert e2e.messages("测试单请人工删除") and not e2e.messages("存档失败")
    assert e2e.ledger.stop_active() is None


def test_archive_adapter_empty_refs_fails_with_code():
    """refs 为空仍 Failed（不发请求），短码 material_refs；Flow 据此写日志并附在群消息后（见下两例）。"""
    from qianshu.approval.flow import archive_code
    from qianshu.approval.ports import ArchiveBatch, Failed
    calls = []
    adapter = ArchiveAdapter(Config({}), publish=lambda *a, **k: calls.append(a))
    batch = ArchiveBatch(application_id="<a1@example.org>", application_text="合成申请", authored_reply="同意", items=())
    result = adapter.publish(batch, True)
    assert result == Failed("material_refs") and calls == [] and archive_code(result.reason) == "material_refs"


def test_archive_failure_logs_code_and_message_carries_it(e2e, caplog):
    import logging

    from qianshu.feishu import archive as A
    e2e.publish.result = A.Failed("prepare", "outlet")
    _live(e2e, Spec("XA_gold", **FUTURE))
    with caplog.at_level(logging.WARNING, logger="qianshu.approval.flow"):
        e2e.run()
    assert "approval_archive outcome=failed stage_reason=prepare:outlet" in caplog.text
    assert e2e.flow.count("create") == 0
    [message] = e2e.messages("存档失败，本批不建（prepare:outlet）")
    assert message.startswith(AT)


def test_archive_unknown_logs_code(e2e, caplog):
    import logging

    from qianshu.feishu import archive as A
    e2e.publish.result = A.Unknown("details", "unconfirmed：已有写入，不得重做")
    _live(e2e, Spec("XA_gold", **FUTURE))
    with caplog.at_level(logging.WARNING, logger="qianshu.approval.flow"):
        e2e.run()
    assert "approval_archive outcome=unknown stage_reason=details:unconfirmed\n" in caplog.text + "\n"
    assert "已有写入" not in caplog.text and e2e.flow.count("create") == 0
    assert e2e.messages("存档结果未知，本批不建（details:unconfirmed）")


# ---------------------------------------------------------------- 5. 登录态过期

def test_login_down_before_claim_then_recovers(e2e):
    """5b：登录失效期间来的同意回复不占用，只报一次「明道云登录失效」并 @；恢复后下一轮正常建单。"""
    e2e.flow.login_ok = False
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run(times=2)
    assert e2e.pipeline.calls == 0 and e2e.flow.count("create") == 0
    assert not e2e.ledger.application_claimed("live", "<a1@example.org>")
    # 0.6.4 起另有逐封提示「明道云登录失效，下一轮重试」（每封一次），这里只数登录失效告警本身。
    [alert] = [m for m in e2e.messages("明道云登录失效") if "下一轮重试" not in m]
    assert alert.startswith(AT)
    e2e.flow.login_ok = True
    e2e.run()
    assert e2e.flow.count("create") == 1 and e2e.messages("已建单 1 条")
    assert len([m for m in e2e.messages("明道云登录失效") if "下一轮重试" not in m]) == 1


def test_session_reads_state_file_each_time_and_refreshes_outlets(tmp_path):
    """5a：会话每次现读；换了会话文件后新值登记进出口比对（群汇报含新会话值即拦）。"""
    state = tmp_path / "state.json"
    state.write_text("old-session-value-0001")
    session = S.MingdaoSession(state, "cookie", read=lambda path, name: Path(path).read_text())
    sent = []
    reporter = Reporter(sent.append, CONFIGURATOR, Config({}))
    archive = ArchiveAdapter(Config({}))
    holder = [()]
    session.listeners.append(lambda: S.refresh_outlets(holder, tuple(session.seen), reporter, archive))
    assert session.token() == "old-session-value-0001"
    state.write_text("new-session-value-0002")
    assert session.token() == "new-session-value-0002"
    assert "new-session-value-0002" in holder[0] and "new-session-value-0002" in archive.sensitive
    assert reporter.guard.blocked("链接 https://x.invalid/?s=new-session-value-0002")
    assert reporter.report(R.NotApproved("含 new-session-value-0002")) == "sent"
    assert "new-session-value-0002" not in sent[0]


def test_session_relogin_failure_raises():
    session = S.MingdaoSession(Path("/nonexistent"), "cookie", read=lambda p, n: "x", login=lambda: False)
    with pytest.raises(RuntimeError):
        session.relogin()


# ---------------------------------------------------------------- 6. 停写告警不被凭据门禁吞掉

def test_stop_write_alert_delivered_when_link_hits_credential_guard():
    app = "syntheticApp123456"
    cfg = Config(dict(MINGDAO_APP_ID=app, MINGDAO_WORKSHEET_ID="sheet", MINGDAO_BASE_URL="https://example.invalid",
                      MINGDAO_VIEW_ID="view"))
    sent = []
    secrets = S.sensitive_values(cfg, "syntheticToken", app, "syntheticCookie")
    adapter = ReportAdapter(Reporter(sent.append, CONFIGURATOR, cfg, secrets), record_url_factory(cfg), "live")
    adapter.report(StopWrite("app", "XA_gold", "rid-0001", ("结束日期",), True))
    [message] = sent
    assert message.startswith(AT) and "回读与写入不一致（结束日期）" in message and "已停写" in message
    assert app not in message and R.fingerprint("rid-0001") in message


def test_degraded_message_rechecked_and_keeps_no_credential():
    """降级后整条再过一次出口检查：凭据既不在链接里、也不在名称里出现。"""
    secret = "合成凭据值-0123456789"
    sent = []
    rep = Reporter(sent.append, CONFIGURATOR, Config({"MINGDAO_PASSWORD": secret}))
    assert rep.report(R.WrongWriteHalt(f"名称{secret}", f"https://x.invalid/{secret}", ("日期",), "rid")) == "sent"
    [message] = sent
    assert secret not in message and message.startswith(AT) and R.fingerprint("rid") in message


# ---------------------------------------------------------------- 7. 群汇报附新写部分（0.6.4 起改口径）
# 0.6.4（编排者追加项 2，依据 AGENTS.md「新写部分附在群汇报里由人工在提交前核对」）：原审核 #7「不带审批原文」撤销，
# 判为同意的汇报在「邮件审批：已判同意」后附新写部分（遮盖邮箱地址，再过出口比对）。

@pytest.mark.parametrize("path", ["built", "unbuilt"])
def test_group_messages_append_authored_after_approved_line(e2e, path):
    if path == "unbuilt":
        e2e.flow.missing.add("甲国")
    _live(e2e, Spec("XA_gold", **FUTURE), reply="张总好，同意，谢谢")
    e2e.run()
    needle = "已建单 1 条" if path == "built" else "本公司缺该类型历史政策"
    [message] = e2e.messages(needle)
    assert "邮件审批：已判同意\n回复新写部分：" in message
    assert "邮件审批：已判同意\n回复新写部分：张总好，同意，谢谢\n" in message + "\n"


# ---------------------------------------------------------------- 8. 连续 3 轮非邮件异常

def test_three_failed_rounds_alert_once_then_recovered():
    outcomes = iter([RuntimeError, RuntimeError, RuntimeError, RuntimeError, None, None])
    events = []

    class _Engine:
        def run_once(self):
            error = next(outcomes)
            if error:
                raise error("合成异常")

        def report(self, event):
            events.append(event)

    rounds = iter(range(6))
    S.run_forever(_Engine(), Event(), wait=lambda _: next(rounds) == 5)
    assert events == [RoundsFailing(3), RoundsRecovered(4)]
    sent = []
    adapter = ReportAdapter(Reporter(sent.append, CONFIGURATOR, Config({})), str, "live")
    for event in events:
        adapter.report(event)
    assert sent[0].startswith(AT) and "连续 3 轮" in sent[0]
    assert "<at " not in sent[1] and "已恢复" in sent[1]


@pytest.mark.parametrize("mode", ["test", "live"])
def test_startup_checks_login_once_before_loop(tmp_path, monkeypatch, mode):
    from test_adapters import _files

    from qianshu import __main__ as cli

    calls = []

    class _Engine:
        def login_ready(self):
            calls.append("login")
            return False

        def run_once(self):
            calls.append("round")

    monkeypatch.setattr("qianshu.logs.setup_logging", lambda config: None)
    monkeypatch.setattr(S, "build_engine", lambda *a, **k: (_Engine(), type("L", (), {"close": lambda self: None})()))
    monkeypatch.setattr(S, "run_forever", lambda engine, stop, **kw: engine.run_once())
    assert cli.main(_files(tmp_path, mode, "anyone_readable")) == 0
    assert calls == ["login", "round"]


# ---------------------------------------------------------------- 0.6.4：重登失败留痕

def test_064_login_down_posts_per_application_notice_once(e2e):
    e2e.flow.login_ok = False
    _live(e2e, Spec("XA_gold", **FUTURE))
    e2e.run(times=2)
    assert not e2e.ledger.application_claimed("live", "<a1@example.org>")
    assert len(e2e.messages("明道云登录失效，下一轮重试")) == 1


@pytest.mark.parametrize(("case", "reason"), [
    ("mismatch", "state_path_mismatch"), ("missing", "missing_dependency"), ("returncode", "returncode"),
    ("timeout", "timeout"), ("error", "error"),
])
def test_064_relogin_failure_logs_reason(monkeypatch, caplog, tmp_path, case, reason):
    import importlib.util
    import subprocess

    state = tmp_path / "x.json" if case == "mismatch" else S._ROOT / ".private" / "mingdao-state.json"
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if case == "missing" else object())
    ran = []

    def run(*args, **kwargs):
        ran.append(1)
        if case == "timeout":
            raise subprocess.TimeoutExpired("x", 300)
        if case == "error":
            raise OSError("合成")
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(subprocess, "run", run)
    with caplog.at_level("WARNING"):
        assert S._login_script(state) is False
    assert f"mingdao_relogin ok=0 reason={reason}" in caplog.text
    assert bool(ran) is (case in ("returncode", "timeout", "error"))


# ---------------------------------------------------------------- 0.6.4 G682：LoginDown 留痕

def test_g682_login_down_logged_and_recorded_in_ledger(e2e, caplog):
    e2e.flow.login_ok = False
    _live(e2e, Spec("XA_gold", **FUTURE))
    with caplog.at_level("WARNING"):
        e2e.run(times=2)
    assert caplog.text.count("approval_login_down reported=1") == 1
    assert e2e.ledger.has_notice(f"login-down:{e2e.clock().date().isoformat()}")
    # 重启（新 Engine，内存标志清空）后同日不重报。
    with caplog.at_level("WARNING"):
        e2e.run()
    assert caplog.text.count("approval_login_down reported=1") == 1
    assert len([m for m in e2e.messages("明道云登录失效") if "下一轮重试" not in m]) == 1


def test_g682_login_down_send_failure_logged_reported_0(e2e, caplog):
    def refuse(text):
        raise R.NotDelivered("合成：群发送未交出")

    e2e.reporter.announce = refuse
    e2e.flow.login_ok = False
    _live(e2e, Spec("XA_gold", **FUTURE))
    with caplog.at_level("WARNING"):
        e2e.run()
    assert "approval_login_down reported=0" in caplog.text
    assert e2e.ledger.has_notice(f"login-down:{e2e.clock().date().isoformat()}")


def test_archive_adapter_own_failure_logs_code(e2e, monkeypatch, caplog):
    """适配层自己产生的 Failed（material_*）也写固定短码日志，群消息附同一短码。"""
    import logging

    from qianshu.approval import adapters

    def boom(parsed, body):
        raise RuntimeError
    monkeypatch.setattr(adapters, "archive_policy", boom)
    _live(e2e, Spec("XA_gold", **FUTURE))
    with caplog.at_level(logging.WARNING, logger="qianshu.approval.flow"):
        e2e.run()
    assert "approval_archive outcome=failed stage_reason=material_columns" in caplog.text
    assert e2e.publish.calls == [] and e2e.flow.count("create") == 0
    assert e2e.messages("存档失败，本批不建（material_columns）")
