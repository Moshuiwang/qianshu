"""S-1-4 适配层与装配：原因归类、重启回读、出口脱敏、分享范围启动核对（D14 / G648）、--approval 入口（合成数据）。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from approval_fakes import T0
from e2e_fakes import COOKIE, CONFIGURATOR, E2E, OFFICIAL_TOKEN, SECRETS, Spec

from qianshu.approval import adapters as AD
from qianshu.approval import service as S
from qianshu.approval.ports import (
    Built, Match, NotApproved, NotBuilt, PlanItem, ResultUnknown, StopWrite, TestDeleteResult,
)
from qianshu.config import Config, ConfigError
from qianshu.feishu import report as R

FUTURE = dict(start="2026-12-20", end="2027-01-20")


@pytest.fixture
def e2e(tmp_path):
    world = E2E(tmp_path)
    yield world
    world.ledger.close()


# ---------------------------------------------------------------- 第 1 项：原因归类

NEW = {
    "跨国或国家不明，整封不建": "跨国",
    "公司不确定：需申请人补充": "公司不确定",
    "缺标签：需配置人先建": "缺标签",
    "优惠字段 penalty_days 适用情况待确认": "适用条件",
    "申请含附件 / 图片未解析，交人工": "申请含附件",
    "邮件读不出，交人工": "邮件读不出",
    "头部读不出，交人工": "头部读不出",
    "新写部分切不准，交人工": "切不准",
}


@pytest.mark.parametrize("reason, category", sorted(NEW.items()))
def test_new_block_categories_are_fixed_report_categories(reason, category):
    assert category in R.BLOCK_REASONS
    assert AD.block_category(reason) == category


def test_drill_summary_reports_new_categories_not_other():
    stats = {"replies": {"logical": 3, "unmatched": 0, "unreadable": 1, "cut_uncertain": 1},
             "applications": {"failed": {"attachments": 1}},
             "by_country": {"甲国": {"items": 2, "buildable": 1,
                                     "reasons": {"公司不确定：需申请人补充": 1}}},
             "by_combo": {"定向政策 × 赠送时长": {"items": 2, "buildable": 1}}, "limit_reached": False,
             "remaining": 0}
    text = R.format_message(AD.drill_summary(stats), str)
    for line in ("公司不确定：1 条", "申请含附件：1 条", "邮件读不出：1 条", "切不准：1 条"):
        assert line in text
    assert R.OTHER_REASON not in text


# ---------------------------------------------------------------- 第 1 项：重启后回读

def _restart_world(e2e):
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>")
    adapter = AD.MingdaoAdapter(e2e.flow)
    e2e.flow.clock = lambda: e2e.clock().timestamp()
    return adapter


def test_restart_readback_restores_from_values_and_link(e2e):
    adapter = _restart_world(e2e)
    e2e.run()
    [row] = e2e.ledger.sends()
    from qianshu.approval.flow import _item_from_ledger
    restored = _item_from_ledger(row)
    assert restored.payload is None and restored.approval_url
    assert adapter.readback(row["record_id"], restored) == Match()


def test_restart_readback_without_values_fails_and_stops(e2e):
    _restart_world(e2e)
    e2e.flow.create = lambda item: __import__("qianshu.mingdao.flow", fromlist=["Created"]).Created(
        "00000099-0000-4000-8000-000000000000")
    engine = e2e.engine()
    adapter = engine.mingdao
    item = PlanItem(key="0", name="XA_gold", country="甲国", policy_type=None, benefit_type=None, values={},
                    buildable=True, approval_url="https://feishu.cn/docx/x")
    result = adapter.readback("00000099-0000-4000-8000-000000000000", item)
    assert result.reason == AD.RESTORE_FAILED
    # 主路把 Failed 当不一致：置停写位。
    assert engine._readback(1, "<a1@example.org>", item, "rid", False, "") is False
    assert e2e.ledger.stop_active() is not None


# ---------------------------------------------------------------- 第 2 项：出口脱敏

def test_group_messages_never_carry_cookie_or_credentials(e2e):
    business = {**SECRETS, "MINGDAO_ACCOUNT": "synthetic-account-0005"}
    secrets = S.sensitive_values(business, OFFICIAL_TOKEN, "synthetic-app-id-0006", COOKIE)
    sent = []
    reporter = R.Reporter(sent.append, CONFIGURATOR, Config(business), sensitive_values=secrets)
    adapter = AD.ReportAdapter(reporter, lambda rid: f"https://md.example.invalid/row/{rid}")
    for secret in secrets:
        for event in (NotBuilt("<r>", "<a>", (("XA_gold", "原因"),), f"同意 {secret}"),
                      Built("<a>", "XA_gold", "rid", False, f"同意 {secret}"),
                      NotApproved("<r>", f"读到 {secret}"),
                      ResultUnknown("<a>", f"名称{secret}", "unknown", ""),
                      StopWrite("<a>", "XA_gold", "rid", (secret,)),
                      TestDeleteResult("【测试】XA_gold", "rid", "failed", secret)):
            adapter.report(event)
    adapter.report(NotBuilt("<r>", "<a>", (("XA_gold", "缺标签：需配置人先建"),), "同意"))
    assert sent, "无凭据的消息照常送达"
    assert not [text for text in sent for secret in secrets if secret in text]
    assert {COOKIE, OFFICIAL_TOKEN, *SECRETS.values()} <= set(secrets)


def test_e2e_reporter_registers_cookie(e2e):
    e2e.application("<a1@example.org>", [Spec("XA_gold", **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", f"同意\n{COOKIE}", raw=True)
    e2e.run()
    assert not [text for text in e2e.sent if COOKIE in text]


# ---------------------------------------------------------------- 第 8 项：分享范围（D14 / G648）与装配

@pytest.mark.parametrize("mode", ["test", "live"])
@pytest.mark.parametrize("value", ["tenant_readable", "tenant_editable", "anyone_editable", "", "closed"])
def test_g648_refuses_share_other_than_anyone_readable_for_test_and_live(mode, value):
    with pytest.raises(ConfigError):
        S.check_share_scope(mode, {S.SHARE_KEY: value} if value else {})


def test_g648_dryrun_only_warns_and_anyone_readable_passes():
    assert S.check_share_scope("dryrun", {S.SHARE_KEY: "tenant_readable"}) == S.SHARE_WARNING
    for mode in ("dryrun", "test", "live"):
        assert S.check_share_scope(mode, {S.SHARE_KEY: "anyone_readable"}) is None


def _files(tmp_path, mode, share, trial=None):
    approval = tmp_path / "approval.env"
    lines = [f"QIANSHU_APPROVAL_MODE={mode}", "QIANSHU_APPROVAL_OWNER_ADDRESS=owner@example.com",
             f"QIANSHU_APPROVAL_STATE_PATH={tmp_path / 'state.sqlite3'}",
             f"QIANSHU_APPROVAL_LIVE_SINCE={T0.isoformat()}", "QIANSHU_APPROVAL_TARGETS=<r1@example.com>",
             f"QIANSHU_APPROVAL_DRILL_DIR={tmp_path / 'drill'}"]
    approval.write_text("\n".join(lines) + "\n")
    business = tmp_path / "business.env"
    business.write_text(f"{S.SHARE_KEY}={share}\n{S.CONFIGURATOR_KEY}=ou_placeholder\n")
    argv = ["--approval", str(approval), "--env-file", str(business), "--mingdao-config", str(tmp_path / "md.json")]
    if trial:
        switches = tmp_path / "switches.env"
        switches.write_text(trial)
        argv += ["--trial-switches", str(switches)]
    return argv


def test_main_refuses_when_050_switch_on(tmp_path, capsys, monkeypatch):
    from qianshu import __main__ as cli
    monkeypatch.setattr(S, "build_engine", lambda *a, **k: pytest.fail("不得装配"))
    assert cli.main(_files(tmp_path, "dryrun", "anyone_readable", "MAIL_TRIAL_RECEIVE_ENABLED=true\n")) == 1
    assert "050 试运行开关" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["test", "live"])
def test_main_refuses_share_scope_not_anyone_readable(tmp_path, capsys, monkeypatch, mode):
    from qianshu import __main__ as cli
    monkeypatch.setattr(S, "build_engine", lambda *a, **k: pytest.fail("不得装配"))
    assert cli.main(_files(tmp_path, mode, "tenant_readable")) == 1
    assert "G648" in capsys.readouterr().err


def test_main_off_does_not_start(tmp_path, capsys, monkeypatch):
    from qianshu import __main__ as cli
    monkeypatch.setattr(S, "build_engine", lambda *a, **k: pytest.fail("不得装配"))
    assert cli.main(_files(tmp_path, "off", "anyone_readable")) == 0


def test_main_dryrun_assembles_and_runs(tmp_path, capsys, monkeypatch):
    from qianshu import __main__ as cli
    calls = []

    class _Engine:
        def run_once(self):
            calls.append("round")

    class _Ledger:
        def close(self):
            calls.append("closed")

    monkeypatch.setattr("qianshu.logs.setup_logging", lambda config: None)
    monkeypatch.setattr(S, "build_engine", lambda *a, **k: (_Engine(), _Ledger()))
    monkeypatch.setattr(S, "run_forever", lambda engine, stop, **kw: engine.run_once())
    assert cli.main(_files(tmp_path, "dryrun", "tenant_readable")) == 0
    assert calls == ["round", "closed"]
    assert S.SHARE_WARNING in capsys.readouterr().err


def test_run_forever_survives_round_errors():
    rounds = []

    class _Engine:
        def run_once(self):
            rounds.append(1)
            raise RuntimeError("合成异常")

    stop = __import__("threading").Event()
    S.run_forever(_Engine(), stop, interval=0, wait=lambda s: len(rounds) >= 2)
    assert len(rounds) == 2


# ---------------------------------------------------------------- G646：不碰 050 状态文件

LEGACY = ("trial-050.sqlite3", "trial-050.dirty", "trial-050.gate")


def _legacy(tmp_path):
    files = {}
    for name in LEGACY:
        path = tmp_path / name
        path.write_bytes(f"合成 050 遗留 {name}".encode())
        files[path] = (path.read_bytes(), path.stat().st_mtime_ns)
    return files


def _watch(monkeypatch):
    import builtins
    import io
    import os
    import sqlite3
    touched = []

    def wrap(module, name):
        original = getattr(module, name)

        def spy(file, *args, **kwargs):
            if "trial-050" in str(file):
                touched.append((name, str(file)))
            return original(file, *args, **kwargs)
        monkeypatch.setattr(module, name, spy)

    for module, name in ((builtins, "open"), (io, "open"), (os, "open"), (sqlite3, "connect"),
                         (os, "unlink"), (os, "remove"), (os, "replace"), (os, "rename"), (os, "stat")):
        wrap(module, name)
    return touched


@pytest.mark.parametrize("mode", ["dryrun", "test"])
def test_g646_new_path_never_touches_050_state_files(tmp_path, monkeypatch, mode):
    files = _legacy(tmp_path)
    world = E2E(tmp_path)
    world.mode, world.live_since = mode, None
    if mode == "test":
        world.targets = ("<r1@example.com>",)
    world.application("<a1@example.org>", [Spec("XA_gold", start="2026-12-20", end="2027-01-20")])
    world.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=1))
    touched = _watch(monkeypatch)
    try:
        world.run(times=2)
        # 入口装配同样只读档位私有文件与业务私有配置（build_engine 换成替身，不连外部系统）。
        monkeypatch.setattr("qianshu.logs.setup_logging", lambda config: None)
        monkeypatch.setattr(S, "build_engine", lambda *a, **k: (type("E", (), {"run_once": lambda self: None})(),
                                                                 type("L", (), {"close": lambda self: None})()))
        monkeypatch.setattr(S, "run_forever", lambda engine, stop, **kw: engine.run_once())
        from qianshu import __main__ as cli
        assert cli.main(_files(tmp_path, mode, "anyone_readable")) == 0
    finally:
        world.ledger.close()
    assert touched == []
    for path, (content, mtime) in files.items():
        assert path.read_bytes() == content and path.stat().st_mtime_ns == mtime


def test_g646_state_path_required_and_not_050(tmp_path, capsys):
    from qianshu import __main__ as cli
    argv = _files(tmp_path, "dryrun", "anyone_readable")
    approval = tmp_path / "approval.env"
    text = approval.read_text()
    approval.write_text("\n".join(l for l in text.splitlines() if "STATE_PATH" not in l) + "\n")
    assert cli.main(argv) == 1 and "QIANSHU_APPROVAL_STATE_PATH" in capsys.readouterr().err
    approval.write_text(text.replace("state.sqlite3", "trial-050.sqlite3"))
    assert cli.main(argv) == 1 and "trial-050" in capsys.readouterr().err
