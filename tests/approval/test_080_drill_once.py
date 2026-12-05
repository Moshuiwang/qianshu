"""080 一次性只读演练入口（Trace #259 S-1-2）：写入为 0、拒绝正式档位与正式台账、水位过滤、样本与试通、费用上限。
全部为合成数据与替身，不连邮箱、明道云、飞书或模型。"""

from __future__ import annotations

import json
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace

import pytest
from approval_fakes import OWNER, T0, World, item

from qianshu.approval import Engine, Ledger
from qianshu.approval import drill_once as D
from qianshu.approval import service as S
from qianshu.approval.__main__ import main as approval_main
from qianshu.approval.adapters import ReportAdapter, record_url_factory
from qianshu.approval.drill import SUMMARY_NOTICE, DrillOptions, fingerprint
from qianshu.approval.ports import Parsed
from qianshu.config import ApprovalSettings, Config
from qianshu.feishu.report import Reporter

UNTIL = T0 - timedelta(days=5)


class MeteredParser:
    """解析替身：每次解析按 cost 记一笔用量（输入 1,000,000 token = 2 美元）。"""

    def __init__(self, meter: D.UsageMeter | None = None, tokens: int = 1_000_000) -> None:
        self.meter = meter
        self.tokens = tokens
        self.calls: list[str] = []

    def parse(self, text, today):
        self.calls.append(text)
        if self.meter is not None:
            self.meter.add("parse", self.tokens, 0)
        return Parsed(("草稿",), country="甲国", original_dates=(("2026-06-01", "2026-06-30"),))


def _pair(world: World, n: int, days_ago: float) -> None:
    when = T0 - timedelta(days=days_ago)
    world.mail.application(f"<app{n}@example.org>", text=f"申请正文：合成政策第 {n} 条", when=when)
    world.mail.reply(f"<rep{n}@example.com>", f"<app{n}@example.org>", "同意", when=when)


def _reporter(announce) -> ReportAdapter:
    return ReportAdapter(Reporter(announce, ("", "配置负责人"), Config({})), record_url_factory(Config({})), "dryrun")


def _drill_engine(world: World, preview, parser, *, state=None, out=None) -> Engine:
    settings = ApprovalSettings(mode="dryrun", owner_address=OWNER, state_path=state or world.tmp / "state.sqlite3",
                                replay_days=D.WINDOW_DAYS, replay_limit=D.REPLAY_CAP,
                                drill_dir=out or world.tmp / "drill")
    ledger = world.ledger if state is None else Ledger(state)
    return Engine(settings, ledger, open_mail=world.mail.open, parser=parser, mingdao=world.mingdao,
                  archive=world.archive, reporter=_reporter(preview), now=world.clock)


def _run(world: World, *, until=UNTIL, newest=10, first=None, budget=1000.0, tokens=1_000_000):
    meter = D.UsageMeter()
    writes: Counter = Counter({key: 0 for key in D.WRITE_KEYS})
    out = world.tmp / "drill"
    preview = D.PreviewAnnounce(out / D.PREVIEW_FILE, writes)
    parser = MeteredParser(meter, tokens)
    engine = _drill_engine(world, preview, parser)
    D.seal(engine, writes)
    recorder = D.Recorder(engine, meter, writes, preview)
    options = DrillOptions(until=until, newest=newest, first=first, halt=D.budget_halt(meter, budget),
                           start=recorder.start, enrich=recorder.enrich)
    rounds = D.run_drill(engine, options, wait=lambda _: None)
    stats = D.summarize(engine, out, meter, writes, options, budget, rounds, preview)
    return SimpleNamespace(engine=engine, parser=parser, stats=stats, writes=writes, out=out, preview=preview,
                           meter=meter)


@pytest.fixture(autouse=True)
def restore_root_logging():
    """drill_once.main 会调用 setup_logging（basicConfig force=True）；每条用例后还原根日志器，避免污染后续用例。"""
    import logging

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
    for handler in handlers:
        if handler not in root.handlers:
            root.addHandler(handler)
    root.setLevel(level)


def test_main_restores_root_logging(tmp_path):
    import logging

    root = logging.getLogger()
    before = list(root.handlers)
    approval, env, mingdao = _files(tmp_path)
    D.main(_argv(approval, env, mingdao, tmp_path / "copy.sqlite3", tmp_path / "out")[1:],
           build=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("合成装配失败")))
    assert list(root.handlers) == before


@pytest.fixture
def world(tmp_path):
    return World(tmp_path, mode="dryrun", live_since=None)


# ---------------------------------------------------------------- 写入为 0

def test_drill_calls_no_write_interface(world):
    world.mingdao.items = [item("1", "甲国-可建一条"),
                           item("2", "甲国-缺模板", buildable=False, reason_code="missing_template",
                                reason="本国缺模板：需配置人先建")]
    _pair(world, 1, days_ago=10)
    run = _run(world)
    # 建单、回读、删除、按名回读、存档、群发一律 0 次。
    assert [c for c in world.mingdao.calls if c[0] in ("create", "readback", "delete", "lookup")] == []
    assert world.archive.calls == []
    assert run.stats["writes"] == {key: 0 for key in D.WRITE_KEYS} and run.stats["writes_total"] == 0
    assert run.stats["complete"] is True
    # 群汇报只落预览文件：逐封「建成 / 未建」预览 + 演练汇总，均未发出。
    text = (run.out / D.PREVIEW_FILE).read_text(encoding="utf-8")
    assert "未发出" in text and text.count("## ") == run.preview.count >= 3
    assert (run.out / D.PREVIEW_FILE).stat().st_mode & 0o077 == 0
    # 逐封 json：会建条目与待写值、转人工按 reason_category、查重结果、用量、写入计数 0。
    record = json.loads((run.out / f"{fingerprint('<app1@example.org>')[:16]}.json").read_text())
    assert [w["name"] for w in record["would_build"]] == ["甲国-可建一条"]
    assert record["would_build"][0]["values"]["gift_days"] == 3
    assert record["manual"] == [{"key": "2", "name": "甲国-缺模板", "category": "needs_configurer",
                                 "reason": "本国缺模板：需配置人先建"}]
    assert record["manual_by_category"] == {"needs_configurer": 1}
    assert {d["key"] for d in record["dedupe"]} == {"1", "2"}
    assert record["usage"] == {"calls": {"parse": 1}, "input_tokens": 1_000_000, "output_tokens": 0, "usd": 2.0}
    assert record["writes"] == {key: 0 for key in D.WRITE_KEYS}
    assert "preview_errors" not in record and "甲国-可建一条" in text and "本国缺模板" in text
    assert run.stats["items"] == {"total": 2, "would_build": 1, "rate": 0.5}
    assert run.stats["manual_by_category"]["needs_configurer"] == 1
    assert run.stats["usage"]["usd"] == 2.0


def test_sealed_ports_refuse_writes(world):
    writes: Counter = Counter()
    engine = world.engine()
    D.seal(engine, writes)
    for call in (lambda: engine.mingdao.create(item(), None), lambda: engine.mingdao.delete_test("rec", "名"),
                 lambda: engine.mingdao.readback("rec", item()), lambda: engine.archive.publish(None, False)):
        with pytest.raises(D.WriteBlocked):
            call()
    assert writes == Counter(mingdao_create=1, mingdao_delete=1, mingdao_readback=1, archive_publish=1)
    assert world.mingdao.calls == [] and world.archive.calls == []
    with engine.open_mail() as reader:
        reader.status("sent")
        with pytest.raises(D.WriteBlocked):
            reader.store("sent", 1, "\\Seen")
    assert writes["mail_write"] == 1


# ---------------------------------------------------------------- 水位、样本、试通、费用上限

def test_watermark_excludes_replies_after_until(world):
    _pair(world, 1, days_ago=10)
    _pair(world, 2, days_ago=2)          # 水位之后
    run = _run(world)
    assert len(run.parser.calls) == 1 and "第 1 条" in run.parser.calls[0]
    assert [r["reply_id"] for r in world.ledger.replay_replies()] == ["<rep1@example.com>"]
    assert run.stats["applications"]["records"] == 1


def test_samples_take_newest_and_first_runs_only_newest(world):
    for n, days in ((1, 30), (2, 20), (3, 10)):
        _pair(world, n, days_ago=days)
    run = _run(world, newest=2, first=1)
    assert len(run.parser.calls) == 1 and "第 3 条" in run.parser.calls[0]
    assert run.stats["complete"] is True and run.stats["sample"]["newest"] == 2


def test_samples_limit(world):
    for n, days in ((1, 30), (2, 20), (3, 10)):
        _pair(world, n, days_ago=days)
    run = _run(world, newest=2)
    assert len(run.parser.calls) == 2 and not any("第 1 条" in t for t in run.parser.calls)


def test_budget_stops_and_reports_where(world):
    for n, days in ((1, 30), (2, 20), (3, 10)):
        _pair(world, n, days_ago=days)
    run = _run(world, budget=3.0)        # 每封 2 美元：跑完第 2 封累计 4 美元 ≥ 3，第 3 封不跑
    assert len(run.parser.calls) == 2
    assert run.stats["halted"]["after"] == 2
    assert run.stats["note"] == "费用达上限，停止于第 2 封"
    assert run.stats["usage"]["usd"] == 4.0 and run.stats["complete"] is True
    summary = json.loads((run.out / "summary.json").read_text())
    assert "停止于第 2 封" in summary["note"] and summary["remaining"] == 1


# ---------------------------------------------------------------- 入口：拒绝正式档位与正式台账

def _files(tmp_path, *, approval_name="drill-approval.env"):
    approval = tmp_path / approval_name
    approval.write_text(f"QIANSHU_APPROVAL_MODE=live\nQIANSHU_APPROVAL_OWNER_ADDRESS={OWNER}\n", encoding="utf-8")
    env = tmp_path / "business.env"
    env.write_text("PLACEHOLDER=1\n", encoding="utf-8")
    mingdao = tmp_path / "mingdao.json"
    mingdao.write_text("{}", encoding="utf-8")
    return approval, env, mingdao


def _argv(approval, env, mingdao, state, out, *extra):
    return ["drill-once", "--approval", str(approval), "--env-file", str(env), "--mingdao-config", str(mingdao),
            "--state", str(state), "--out", str(out), "--until", UNTIL.isoformat(), "--samples", "10",
            "--budget-usd", "5", *extra]


def test_refuses_official_approval_env(tmp_path):
    approval, env, mingdao = _files(tmp_path, approval_name="approval-060.env")
    code = D.main(_argv(approval, env, mingdao, tmp_path / "copy.sqlite3", tmp_path / "out")[1:],
                  build=lambda *a, **k: pytest.fail("不得装配"))
    assert code == 2


@pytest.mark.parametrize("name", ["approval-060.sqlite3", "approval-060.sqlite3-wal", "approval-060.sqlite3-shm"])
def test_refuses_official_state(tmp_path, name):
    root = tmp_path / "checkout"
    (root / ".private").mkdir(parents=True)
    official = root / ".private" / name
    official.write_bytes(b"")
    with pytest.raises(D.DrillRefused):
        D.check_paths(tmp_path / "drill.env", official, roots=[root])
    # 换个名字的符号链接指过去也拒绝。
    link = tmp_path / "copy.sqlite3"
    link.symlink_to(official)
    with pytest.raises(D.DrillRefused):
        D.check_paths(tmp_path / "drill.env", link, roots=[root])


def test_allows_copy_outside_private_root(tmp_path):
    root = tmp_path / "checkout"
    copy = root / ".private" / "trace" / "080" / "s0-1" / "approval-060.sqlite3"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(b"")
    D.check_paths(tmp_path / "drill.env", copy, roots=[root])
    with pytest.raises(D.DrillRefused):
        D.check_paths(tmp_path / "drill.env", copy.with_name("approval-060.sqlite3-wal"), roots=[root])


def test_main_refuses_this_checkouts_official_state(tmp_path):
    approval, env, mingdao = _files(tmp_path)
    state = D._ROOT / ".private" / "approval-060.sqlite3"
    code = D.main(_argv(approval, env, mingdao, state, tmp_path / "out")[1:], build=lambda *a, **k: pytest.fail("不得装配"))
    assert code == 2


# ---------------------------------------------------------------- 入口：装配注入（去掉注入即转红）

def _fake_build(world, captured):
    def build(settings, business, mingdao_config, **kw):
        captured.update(kw, settings=settings)
        ledger = Ledger(settings.state_path)
        engine = Engine(settings, ledger, open_mail=world.mail.open, parser=MeteredParser(),
                        mingdao=world.mingdao, archive=kw.get("archive") or world.archive,
                        reporter=_reporter(kw.get("announce") or (lambda text: captured.setdefault("sent", []).append(text))),
                        now=world.clock)
        return engine, ledger
    return build


def test_main_injects_preview_reporter_and_refusing_archive(world, capsys):
    _pair(world, 1, days_ago=10)
    _pair(world, 2, days_ago=2)
    approval, env, mingdao = _files(world.tmp)
    state, out = world.tmp / "copy" / "state.sqlite3", world.tmp / "out"
    captured: dict = {}
    code = D.main(_argv(approval, env, mingdao, state, out)[1:], build=_fake_build(world, captured),
                  wait=lambda _: None)
    assert code == 0, capsys.readouterr().err
    assert "sent" not in captured                     # 没有任何一条走到「真发送」
    assert isinstance(captured.get("announce"), D.PreviewAnnounce)
    assert isinstance(captured.get("archive"), D.RefusingArchive)
    assert captured["on_model_usage"] is not None and captured["fill_call"] is not None
    assert captured["settings"].mode == "dryrun" and captured["settings"].state_path == state
    stats = json.loads((out / D.SUMMARY_FILE).read_text())
    assert stats["writes_total"] == 0 and stats["applications"]["records"] == 1
    assert stats["group_preview"]["messages"] >= 2
    assert "档位文件写的是 live" in capsys.readouterr().err


def test_drill_once_registered_in_approval_main(monkeypatch):
    got = []
    monkeypatch.setattr(D, "main", lambda argv: got.append(argv) or 0)
    assert approval_main(["drill-once", "--samples", "1"]) == 0 and got == [["--samples", "1"]]


def test_main_warns_when_copy_already_has_summary(world, capsys):
    approval, env, mingdao = _files(world.tmp)
    state = world.tmp / "copy" / "state.sqlite3"
    state.parent.mkdir()
    ledger = Ledger(state)
    ledger.notice_once(SUMMARY_NOTICE, T0)
    ledger.close()
    code = D.main(_argv(approval, env, mingdao, state, world.tmp / "out")[1:], build=_fake_build(world, {}),
                  wait=lambda _: None)
    assert code == 2 and "drill-summary" in capsys.readouterr().err


def test_make_reporter_with_announce_skips_feishu(monkeypatch, tmp_path):
    import qianshu.feishu.settings as FS

    monkeypatch.setattr(FS, "load_settings", lambda *a, **k: pytest.fail("演练不得装配飞书通道"))
    sent = []
    reporter = S.make_reporter({}, Config({}), (), tmp_path / "env", sent.append)
    assert reporter.announce == sent.append
    with pytest.raises(pytest.fail.Exception):
        S.make_reporter({}, Config({}), (), tmp_path / "env", None)


# ---------------------------------------------------------------- 用量

def test_metered_fill_call_matches_fill_call_and_reports_usage(monkeypatch):
    import qianshu.ai.anthropic as A
    from contextlib import contextmanager

    from qianshu.approval.fill import anthropic_call

    seen = []

    class Client:
        class messages:  # noqa: N801
            @staticmethod
            def create(**kwargs):
                seen.append(kwargs)
                return SimpleNamespace(content=[SimpleNamespace(type="text", text="{}")],
                                       usage=SimpleNamespace(input_tokens=120, output_tokens=30))

    @contextmanager
    def client(**kwargs):
        seen.append(kwargs)
        yield Client()

    monkeypatch.setattr(A, "trial_client", client)
    config = {"ANTHROPIC_API_KEY": "合成", "ANTHROPIC_MODEL": "合成模型"}
    assert anthropic_call(config)("系统", "用户") == "{}"
    usage = []
    assert D.metered_fill_call(config, on_usage=lambda *a: usage.append(a))("系统", "用户") == "{}"
    assert seen[0] == seen[2] and seen[1] == seen[3]          # 同一客户端参数、同一 create 参数
    assert usage == [("fill", 120, 30)]


def test_usage_meter_and_tokens():
    meter = D.UsageMeter(price_input=2.0, price_output=10.0)
    meter.add("parse", 1000, 500)
    meter.add("fill", 0, 100)
    assert meter.snapshot() == {"calls": {"parse": 1, "fill": 1}, "input_tokens": 1000, "output_tokens": 600,
                                "usd": 0.008}
    assert S._tokens(None, 7) == 7 and S._tokens(5, 7) == 5 and S._tokens(None, None) == 0
