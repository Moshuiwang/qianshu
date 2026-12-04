import asyncio
import json
import time
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from qianshu.feishu.trial_listener import ApprovalSettings, Listener, checked_transport, send_trial_message
from qianshu.mail.trial_state import Store


def settings():
    return ApprovalSettings("app", "private-app-key", "group", "bot", frozenset({"owner"}),
                            trial_credentials=(), trial_credentials_complete=True)


def switches():
    return dict(MAIL_TRIAL_RECEIVE_ENABLED="true", MAIL_TRIAL_CARD_ENABLED="true",
                MAIL_TRIAL_CREATE_ENABLED="true", MAIL_TRIAL_CREATE_COUNTRY="区域甲",
                MAIL_TRIAL_APPROVER_OPEN_IDS="ou_actor")


def setup_card(path, *, countries=("区域甲", "区域甲"), attachments=0):
    from dataclasses import fields
    from qianshu.draft import DraftField, OfferPolicyDraft
    from qianshu.feishu.trial_approval import Journal
    from qianshu.mail.trial_cards import decision_pages
    from qianshu.parse import ParsedPolicyDraft
    from qianshu.parse.protocol import FieldResult, StatementStatus
    from qianshu.pipeline import _Policy
    from qianshu.validate import ValidationResult
    store = Store(path)
    day = datetime(2030, 1, 1, 1, tzinfo=UTC)
    with store.write() as db:
        db.execute("INSERT INTO mailbox(scope,state) VALUES('s','active')")
        db.execute("INSERT INTO registration(id,scope,version,status,attachments) VALUES(1,'s',1,'done',?)",
                   (attachments,))
    j = Journal(store.db)
    j.rotate("session", "启动")
    text = "\n".join(f"{f}：明细{n}" for n, f in enumerate(
        ("活动周期", "每个标签的用户数", "政策内容", "使用场景", "标签名称")))
    trial = SimpleNamespace(store=store, config={}, clock=lambda: day, sensitive=())
    drafts, policies = [], []
    for n, country in enumerate(countries):
        draft = ParsedPolicyDraft(**{f.name: DraftField() for f in fields(OfferPolicyDraft)})
        draft.policy_type.value = "定向政策"
        draft.trigger_once.value = "否"
        draft.effective_multiplier.value = 1
        draft.maintain_mutual_exclusion_group.value = "是"
        draft.benefit_type.value = f"组合{n}"
        draft.source_span = (0, len(text))
        # 仅替换模型返回的国家事实，仍调用正式的资格检查和预览。
        field = FieldResult(SimpleNamespace(status=StatementStatus.CERTAIN), country, bool(country),
                            needs_confirmation=not country)
        draft.field_results = {"country": field}
        draft.to_dict = lambda: {"sample": True}
        drafts.append(draft)
        policies.append(_Policy(draft, (), {}, ValidationResult(())))
    pages = []
    card = decision_pages(trial, store.row("SELECT * FROM registration"), text, pages, drafts, policies, False,
                          (switches(), {"verified_combinations": [["定向政策", "组合0"]]}, "ou_config"),
                          attachments != 0)
    return store, j, card, pages


@pytest.mark.parametrize("countries", [("区域乙",), ("",), ("区域甲", "区域乙")])
def test_review_only_countries(tmp_path, countries):
    store, _, _, pages = setup_card(tmp_path / "db", countries=countries)
    with closing(store.db):
        assert store.row("SELECT readonly FROM trial_card")[0] == 1
        display = json.dumps(pages, ensure_ascii=False)
        assert "本国未开建单，仅供核对" in display and '"button"' not in display


@pytest.mark.parametrize("attachments", [1, None])
def test_attachment_batch_has_no_preview_or_actions(tmp_path, attachments):
    store, _, _, pages = setup_card(tmp_path / "db", attachments=attachments)
    with closing(store.db):
        snapshot = json.loads(store.row("SELECT snapshot FROM trial_card")[0])
        assert snapshot["eligible"] == [] and snapshot["preview"] is None
        display = json.dumps(pages, ensure_ascii=False)
        assert "整批转人工" in display and '"button"' not in display


def test_mixed_combinations_bind_complete_preview(tmp_path):
    store, _, _, pages = setup_card(tmp_path / "db")
    with closing(store.db):
        snapshot = json.loads(store.row("SELECT snapshot FROM trial_card")[0])
        assert snapshot["pages"] == pages and snapshot["eligible"] == [1]
        assert len(snapshot["preview"]) == 64
        display = json.dumps(pages, ensure_ascii=False)
        assert all(s in display for s in ("该类型尚未经真实回读验证", "存档预览", "定向政策汇总行"))
        assert [b["value"]["action"] for b in pages[-1]["elements"][-1]["elements"][-1]["actions"]] == ["verify", "approve", "reject"]


def test_bound_card_callback(tmp_path, monkeypatch):
    from qianshu.feishu.trial_approval import recovery
    path = tmp_path / "trial-050.sqlite3"
    store, journal, card, pages = setup_card(path)
    now = [datetime(2030, 1, 1, 1, tzinfo=UTC).timestamp()]
    checked = SimpleNamespace(is_member=AsyncMock(return_value=True))
    monkeypatch.setattr("qianshu.feishu.trial_listener.checked_transport", lambda *_: checked)
    # 建立连接后才准备实际卡片。
    listener = Listener(path, settings(), switches, clock=lambda: now[0])
    origin = SimpleNamespace(close_code=None)
    listener.rotate(origin, "连接")
    with store.write() as db:
        db.execute("UPDATE registration SET version=2")
    journal.prepare("live", 1, 2, listener.session, "区域甲",
                    json.loads(store.row("SELECT snapshot FROM trial_card WHERE card=?", card)[0]),
                    False, now[0])
    def trigger(action, actor="ou_actor", **changes):
        now[0] += 1
        event = SimpleNamespace(context=SimpleNamespace(open_message_id="message", open_chat_id="group"),
                                operator=SimpleNamespace(open_id=actor),
                                action=SimpleNamespace(value=dict(card="live", format=1, registration=1,
                                                                  version=2, action=action)))
        for key, value in changes.items():
            setattr(event.context, key, value)
        header = SimpleNamespace(event_type="card.action.trigger", event_id=str(now[0]), create_time=str(int(now[0])))
        return asyncio.run(listener.record(SimpleNamespace(event=event, header=header), origin, time.monotonic() + 2.5)).toast.content

    assert "不符" in trigger("verify")
    with store.write() as db:
        for i in range(1, len(pages)+1):
            key = str(i)
            db.execute("INSERT INTO card_intent VALUES(?,1,2,?,'sent','')", (key, i))
            journal.received(key, "message" if i == len(pages) else "page" + key)
        journal.bind("live", now[0])
    assert "名单不符" in trigger("reject", actor="ou_outside")
    assert "来源不符" in trigger("verify", open_chat_id="other")
    checked.is_member.side_effect = TimeoutError
    assert "未能确认" in trigger("verify")
    checked.is_member.side_effect = None
    assert "已核验" in trigger("verify")
    assert "执行器未就绪" in trigger("approve")
    assert {r["kind"] for r in recovery(store.db)} >= {"trial_task", "trial_card"}
    store.db.close()


def test_trial_outlet_blocks_before_token_and_sdk(tmp_path):
    login = tmp_path / "mingdao-state.json"
    login.write_text(json.dumps({"cookies": [{"value": "synthetic-session-fragment"}]}))
    login.chmod(0o600)
    transport = checked_transport(settings(), tmp_path)
    transport._tenant_token = AsyncMock(side_effect=AssertionError)
    transport.im.message.acreate = AsyncMock(side_effect=AssertionError)
    with pytest.raises(Exception):
        send_trial_message(transport, {"excerpt": "session-fragment"}, "fixed", True, Mock())
    transport._tenant_token.assert_not_awaited()
    transport.before_send = None
    with pytest.raises(RuntimeError, match="出口检查器"):
        send_trial_message(transport, "notice", "fixed", False, Mock())
    transport._tenant_token.assert_not_awaited()


def _outgoing(transport, text, token, fresh=False):
    """不发网络：按真实出口顺序走一遍令牌请求、消息内容与消息 HTTP 请求的检查。text 为 dict 时按卡片发。"""
    import httpx
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
    http = transport.order_http
    card = isinstance(text, dict)
    body = (CreateMessageRequestBody.builder().receive_id(transport.settings.chat_id)
            .msg_type("interactive" if card else "text")
            .content(json.dumps(text if card else {"text": text}, ensure_ascii=False)).uuid("fixed-uuid").build())
    request = CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
    with httpx.Client() as client, transport.trial_action(lambda: None, fresh=fresh):
        http.check_request(http.request(client, http.token_request(), "token"))
        transport.before_send("tenant_credential", token)
        transport.before_send("message", {"receive_id": body.receive_id, "content": body.content, "uuid": "fixed-uuid"})
        http.check_request(http.request(client, request, "message", token))


@pytest.mark.parametrize("text", ["收到，待核对 1 封。", "邮箱水位已冻结，本账户已登记 7 封，待人工对账。",
                                  "收信水位区间有 5 个未知位置，待人工对账。"])
def test_trial_outlet_passes_notices_with_url_and_short_private_values(tmp_path, text):
    # G572：网址型私有配置的「https://」片段、统计 cookie「1」这类短值曾把出卡档的全部群消息拦下。
    login = tmp_path / "mingdao-state.json"
    login.write_text(json.dumps({"cookies": [{"value": "1"}, {"value": "synthetic-session-fragment"}]}))
    login.chmod(0o600)
    base = settings()
    configured = ApprovalSettings(
        base.app_id, base.app_secret, base.chat_id, base.bot_open_id, base.allowed_senders,
        handoff_sensitive_urls=frozenset({"https://wiki.example.invalid/private-page"}),
        trial_credentials=(("MINGDAO_BASE_URL", "https://records.example.invalid"), ("MAIL_SENT_FOLDER", "Sent")),
        trial_credentials_complete=True)
    transport = checked_transport(configured, tmp_path)
    _outgoing(transport, text, "t-q8w7e6r5t4y3u2i1o0p9")
    from qianshu.mingdao.create_order import OutletConflict
    # 网址整值、长 cookie 片段、短配置值整值仍拦。
    labels = {}
    for leak in ("见 https://records.example.invalid 。", "片段 session-fragment", "已存 Sent 夹"):
        with pytest.raises(OutletConflict) as caught:
            _outgoing(transport, leak, "t-q8w7e6r5t4y3u2i1o0p9")
        labels[leak] = caught.value.labels
    assert labels == {"见 https://records.example.invalid 。": ("setting:MINGDAO_BASE_URL",),
                      "片段 session-fragment": ("cookie",), "已存 Sent 夹": ("setting:MAIL_SENT_FOLDER",)}


def test_trial_outlet_survives_tenant_token_rotation(tmp_path):
    # G581/G582：新旧令牌共用 8 字前缀时，换令牌后照常放行；旧令牌整值或其独有片段出现在正文仍拦。
    from qianshu.mingdao.create_order import OutletConflict
    base = settings()
    configured = ApprovalSettings(base.app_id, base.app_secret, base.chat_id, base.bot_open_id, base.allowed_senders,
                                  trial_credentials=(), trial_credentials_complete=True)
    transport = checked_transport(configured, tmp_path)
    old, new = "t-g1044aXq8w7e6r5t4y3u2i1o0p9z", "t-g1044aMn3b4v5c6x7z8l9k0j1h2"
    _outgoing(transport, "卡片结果未能确认，请配置负责人核对。", old)
    _outgoing(transport, "卡片结果未能确认，请配置负责人核对。", new)
    for leak in (f"旧令牌 {old}", "片段 q8w7e6r5t4"):
        with pytest.raises(OutletConflict) as caught:
            _outgoing(transport, leak, new)
        assert caught.value.labels == ("tenant",)  # 日志只给类别，不带令牌值
    # 兜底重试的新检查器：不带运行中累积的令牌片段，但旧令牌整值仍按内容检查拦下。
    # 用与旧令牌无共有片段的令牌，确保拦下来自整值内容检查而不是片段检查。
    third = "t-ZZ99plmoknijbuhvygctfxrdesz"
    _outgoing(transport, "登记 2 的试运行消息在本地被拦截，未建单，转人工核对私有登记。", third, fresh=True)
    with pytest.raises(OutletConflict) as caught:
        _outgoing(transport, f"旧令牌 {old}", third, fresh=True)
    assert caught.value.labels == ("tenant",)
    # 新检查器内取到的令牌同步登记到主检查器：其片段出现在主路径正文里仍拦。
    with pytest.raises(OutletConflict):
        _outgoing(transport, "片段 plmoknijbuhv", new)


def test_consumer_log_records_outlet_block_without_values(tmp_path):
    # G582：子进程的 E-TRIAL-* 与出口拦截落到 consumer.log，只记出口、登记号、类别，不记值。
    import logging
    from qianshu.feishu.trial_consumer import _log_to
    from qianshu.mail.trial import _labels
    from qianshu.mingdao.create_order import OutletConflict
    log = tmp_path / "consumer.log"
    root = logging.getLogger()
    before = list(root.handlers), root.level
    try:
        _log_to(log, ("synthetic-secret-value",))
        exc = OutletConflict([("tenant", "t-synthetic-token"), ("setting", 0, "MAIL_SENT_FOLDER")])
        logging.getLogger("qianshu.mail.trial").error("E-TRIAL-MANUAL 出口=card 登记=%s 类别=%s", 2, _labels(exc))
        logging.getLogger("qianshu.mail.trial").error("泄漏 synthetic-secret-value")
    finally:
        for handler in root.handlers[:]:
            if handler not in before[0]:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(before[1])
    text = log.read_text()
    assert "E-TRIAL-MANUAL 出口=card 登记=2 类别=setting:MAIL_SENT_FOLDER,tenant" in text
    assert "t-synthetic-token" not in text and "synthetic-secret-value" not in text
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


def _email_transport(tmp_path):
    base = settings()
    owner = "Owner.Person@corp-example.com"
    configured = ApprovalSettings(
        base.app_id, base.app_secret, base.chat_id, base.bot_open_id, base.allowed_senders,
        handoff_sensitive_values=(owner, "handoff-secret-value-xyz"),
        handoff_sensitive_names=("MAIL_USER", "MINGDAO_PASSWORD"),
        trial_credentials=(("MAIL_APPROVER", owner), ("MINGDAO_ACCOUNT", owner)),
        trial_credentials_complete=True)
    return checked_transport(configured, tmp_path), owner


def test_trial_outlet_email_values_match_whole_address_only(tmp_path):
    # G583/G584：邮箱地址形态的配置值只按整值（不分大小写）核对，同域名的其他地址放行；其他凭据规则不变。
    from qianshu.mingdao.create_order import OutletConflict
    transport, owner = _email_transport(tmp_path)
    token = "t-q8w7e6r5t4y3u2i1o0p9"
    _outgoing(transport, "抄送 colleague.one@corp-example.com，回复 another@corp-example.com", token)
    labels = {}
    for leak in (f"发件人 {owner}", f"发件人 {owner.lower()}", f"发件人 {owner.upper()}",
                 "片段 cret-value-x", f"令牌 {token[2:12]}"):
        with pytest.raises(OutletConflict) as caught:
            _outgoing(transport, leak, token)
        labels[leak] = caught.value.labels
    assert labels[f"发件人 {owner}"] == ("handoff:MAIL_USER", "setting:MAIL_APPROVER", "setting:MINGDAO_ACCOUNT")
    assert labels[f"发件人 {owner.upper()}"] == labels[f"发件人 {owner}"]
    assert labels["片段 cret-value-x"] == ("handoff:MINGDAO_PASSWORD",)
    assert labels[f"令牌 {token[2:12]}"] == ("tenant",)


@pytest.mark.parametrize("key,value", [
    ("MINGDAO_PASSWORD", "owner.person@corp-example.com"),      # 邮箱形态但登记在密码键下
    ("MAIL_TEST_MARKER", "Pa55Zq@Wxyzuv.2026Kk"),               # 含 @ 与点，但末段不是字母顶级域
    ("MAIL_TEST_MARKER", "https://svcuser:Sup3rSecretPw@proxy.corp-example.com:8443/v1"),
])
def test_trial_outlet_email_rule_keeps_fragments_for_other_secrets(tmp_path, key, value):
    # 审核 P2：只有真正的邮箱形态、且不在密钥类键名下的值才降为整值核对；其余仍按 8 字片段拦。
    from qianshu.mingdao.create_order import OutletConflict
    base = settings()
    configured = ApprovalSettings(base.app_id, base.app_secret, base.chat_id, base.bot_open_id, base.allowed_senders,
                                  trial_credentials=((key, value),), trial_credentials_complete=True)
    transport = checked_transport(configured, tmp_path)
    with pytest.raises(OutletConflict):
        _outgoing(transport, "片段 " + value[3:15], "t-q8w7e6r5t4y3u2i1o0p9")


def test_trial_outlet_same_handoff_key_with_two_values_keeps_both(tmp_path):
    # 审核 P2：两份配置同一键名取值不同时，两个值各自登记，不互相覆盖。
    from qianshu.mingdao.create_order import OutletConflict
    base = settings()
    configured = ApprovalSettings(base.app_id, base.app_secret, base.chat_id, base.bot_open_id, base.allowed_senders,
                                  handoff_sensitive_values=("first-secret-value-abc", "second-secret-value-xyz"),
                                  handoff_sensitive_names=("MAIL_PASSWORD", "MAIL_PASSWORD"),
                                  trial_credentials=(), trial_credentials_complete=True)
    transport = checked_transport(configured, tmp_path)
    for leak in ("first-secret-value-abc", "second-secret-value-xyz"):
        with pytest.raises(OutletConflict) as caught:
            _outgoing(transport, leak, "t-q8w7e6r5t4y3u2i1o0p9")
        assert caught.value.labels == ("handoff:MAIL_PASSWORD",)


def test_trial_outlet_sends_long_quoted_card_with_same_domain_addresses(tmp_path):
    # 今天被拦的卡面结构：来源、处理状态、长申请原文分段；原文引用同域名同事的信头与签名，整卡各页都能发出。
    from dataclasses import replace
    from qianshu.feishu.cards import CardLine, detail_pages, result_card
    transport, owner = _email_transport(tmp_path)
    quoted = "\n".join(f"From: person{i} <person{i}@corp-example.com>\nCc: team{i}@corp-example.com\n"
                       f"第 {i} 段引用正文，申请某国某政策调整。" for i in range(60))
    lines = [CardLine("处理状态", "转人工"), CardLine("说明", "合成用例"), CardLine("申请原文", quoted)]
    pages = detail_pages("试运行邮件", lines)
    assert len(quoted) > 3000  # 申请原文按 1500 字分成多段
    for i, page in enumerate(pages, 1):
        _outgoing(transport, result_card(replace(page, number=i, total=len(pages))), "t-q8w7e6r5t4y3u2i1o0p9")


@pytest.mark.skip(reason="050 试运行路径 0.6.0 起不装配（Trace #221 S-1-4），用例删除留到 W5")
def test_single_connection_callback_then_disabled_cli_recovery(tmp_path, monkeypatch):
    import sqlite3
    from threading import Event
    from qianshu import __main__ as cli
    from qianshu.feishu import trial_consumer, trial_listener
    from qianshu.feishu.state import State
    from tests.feishu.startup_replay import observe
    from tests.feishu.test_trial_approval import bind, click

    path = tmp_path / "trial-050.sqlite3"
    store = Store(path)
    with store.write() as db:
        from qianshu.feishu.trial_approval import Journal
        db.execute("INSERT INTO mailbox(scope,state) VALUES('s','active')")
        db.execute("INSERT INTO registration(id,scope,version,attachments,status) VALUES(1,'s',1,0,'done')")
    journal = Journal(store.db)
    journal.rotate("session", "连接")
    bind(journal)
    assert "已核验" in click(journal, "verify")
    assert "执行器未就绪" in click(journal, "approve")
    with store.write() as db:
        db.execute("""UPDATE trial_card SET snapshot=json_set(snapshot,'$.contact','ou_config')""")
    store.db.close()
    assert {r["kind"] for r in State.recovery_list(path)} >= {"trial_task", "trial_card"}
    switch_file = tmp_path / "switches"
    switch_file.write_text("")
    monkeypatch.setattr(cli, "load_handoff_settings", lambda *a, **k: (settings(), tmp_path / "mention"))
    monkeypatch.setattr(trial_consumer, "load_approval_settings", lambda *_: (settings(), tmp_path / "mention"))
    delivered = Event()
    observe(monkeypatch, delivered)
    deliveries = []

    def send(transport, content, uuid, card, claim):
        claim()
        deliveries.append(content)
        delivered.set()
        return "ok"

    monkeypatch.setattr(trial_listener, "send_trial_message", send)
    assert cli.main(["--handoff-only", "--trial-switches", str(switch_file)]) == 0
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT status FROM trial_task").fetchone()[0] == "closed"
        bodies = db.execute("SELECT body FROM trial_notification").fetchall()
        assert bodies and all("未建单" in row[0] for row in bodies)
    assert delivered.is_set() and deliveries
    assert all('<at user_id="ou_config">' in message for message in deliveries)


def test_cli_recovery_lists_confirmations_and_approvals(tmp_path, monkeypatch, capsys):
    # 同一试运行登记库：冻结确认请求与审批恢复事项须由守望者一次调用全部列出。
    from qianshu import __main__ as cli
    from qianshu.feishu.trial_approval import Journal
    from qianshu.mail.trial_state import _REQUEST_SCHEMA
    from tests.feishu.test_trial_approval import bind, click

    path = tmp_path / "trial-050.sqlite3"
    store = Store(path)
    with store.write() as db:
        db.execute("INSERT INTO mailbox(scope,state) VALUES('s','active')")
        db.execute("INSERT INTO registration(id,scope,version,attachments,status) VALUES(1,'s',1,0,'done')")
        db.execute(_REQUEST_SCHEMA)
        db.execute("""INSERT INTO recovery_request(scope,generation,validity,cursor,freeze_id,actor,requested)
            VALUES('s',1,1,1,0,0,'2030-01-01T00:00:00+00:00')""")
    journal = Journal(store.db)
    journal.rotate("session", "连接")
    bind(journal)
    assert "已核验" in click(journal, "verify")
    assert "执行器未就绪" in click(journal, "approve")
    store.db.close()
    for key in ("MAIL_USER", "MAIL_PASSWORD", "MINGDAO_ACCOUNT", "MINGDAO_PASSWORD",
                "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "AI_BACKUP_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert cli.main(["--state", str(path), "--list-recovery"]) == 0
    output = capsys.readouterr()
    rows = json.loads(output.out)
    confirmations = [row for row in rows if "kind" not in row]
    assert [(row["scope"], row["status"]) for row in confirmations] == [("s", "pending")]
    assert {row["kind"] for row in rows if "kind" in row} >= {"trial_task", "trial_card"}
    assert "确认请求数 1" in output.err and "审批恢复事项数" in output.err
