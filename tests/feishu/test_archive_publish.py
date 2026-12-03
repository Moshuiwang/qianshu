"""060 主路存档 publish：成功 / 失败 / 未知，未知不重试，测试标记，出口比对。合成数据。"""

from dataclasses import replace
from datetime import date

import pytest

from qianshu.config import Config
from qianshu.draft import SourceExcerpt
from qianshu.feishu import archive as a

_DOMAIN = "https://" + "feishu.cn"
_SECRET = "合成凭据值-0123456789"
_STAGE = {"create": "create", "Created": "details", "share": "share", "Target": "summary:targeted",
          "Public": "summary:public"}


class Stub:
    def __init__(self, lose=None, reject=None, read_fail=False):
        self.lose, self.reject, self.read_fail = lose, reject, read_fail
        self.calls = []
        self.writes = []
        self.permission = {}

    def request(self, method, path, *, query, body):
        self.calls.append((method, path))
        if path.endswith("get_node"):
            if self.read_fail:
                raise TimeoutError
            return {"node": {"obj_token": "Target", "obj_type": "docx"}}
        if method == "GET" and not path.endswith("/public"):
            return {"document": {"document_id": path.split("/")[-1]}}
        if method == "GET":
            return {"permission_public": self.permission}
        if method == "PATCH":
            stage = "share"
        elif path.endswith("/children"):
            stage = path.split("/")[-4]
        else:
            stage = "create"
        self.writes.append((stage, body))
        if self.reject == stage:
            raise a.ArchiveRejected
        if self.lose == stage:
            raise TimeoutError
        if stage == "share":
            self.permission = body
            return {}
        if stage == "create":
            return {"document": {"document_id": "Created"}}
        return {"children": [{"block_id": f"b{i}"} for i in range(len(body["children"]))]}


@pytest.fixture
def env():
    cfg = Config({a._ROUTES["定向政策"]: _DOMAIN + "/wiki/Node", a._ROUTES["公开政策"]: _DOMAIN + "/docx/Public",
                  a._SHARE: "anyone_readable", "FEISHU_APP_ID": "syntheticapp",
                  "FEISHU_APP_SECRET": "synthetickey"})
    texts = ("活动原文", "数量原文", "政策原文", "场景原文", "标签原文")
    body = "\n".join(texts)
    group = {f: SourceExcerpt(start=body.index(v), text=v) for f, v in zip(a._FIELDS, texts)}
    batch = a.PublishBatch("v1", date(2030, 1, 1), "区域甲", body,
                           tuple(a.ArchivePolicy(k, (group,)) for k in a._ROUTES), True)
    return cfg, batch


def _summaries(stub):
    return [body["children"][0]["text"]["elements"][0]["text_run"]["content"]
            for stage, body in stub.writes if stage in ("Target", "Public")]


@pytest.mark.parametrize("test", [False, True])
def test_publish_success_and_test_marker(env, test):
    cfg, batch = env
    stub = Stub()
    result = a.publish(batch, test, config=cfg, transport=stub)
    assert result == a.Link(_DOMAIN + "/docx/Created")
    title = stub.writes[0][1]["title"]
    rows = _summaries(stub)
    assert len(rows) == 2
    if test:
        assert title == "【测试】申请存档 20300101"
        assert all(r == "【测试】20300101　区域甲　1 条　" for r in rows)
    else:
        assert title == "申请存档 20300101"
        assert all(r == "20300101　区域甲　1 条　" for r in rows)
    assert stub.permission == {"link_share_entity": "anyone_readable", "external_access_entity": "open"}


@pytest.mark.parametrize("stage", ["create", "Created", "share", "Target", "Public"])
def test_publish_unknown_is_not_retried(env, stage):
    cfg, batch = env
    stub = Stub(lose=stage)
    result = a.publish(batch, False, config=cfg, transport=stub)
    assert result == a.Unknown(_STAGE[stage], "unconfirmed" if stage == "create" else "unconfirmed：已有写入，不得重做")
    # 出错那一步只发了一次，之后不再有任何写请求。
    assert [s for s, _ in stub.writes].count(stage) == 1
    assert stub.writes[-1][0] == stage


def test_publish_unknown_write_count_exact(env):
    cfg, batch = env
    stub = Stub(lose="create")
    assert isinstance(a.publish(batch, False, config=cfg, transport=stub), a.Unknown)
    assert len(stub.writes) == 1


def test_publish_create_rejected_is_failed_prepare(env):
    cfg, batch = env
    stub = Stub(reject="create")
    assert a.publish(batch, False, config=cfg, transport=stub) == a.Failed("prepare", "create_rejected")


@pytest.mark.parametrize("stage", ["Created", "share", "Target", "Public"])
def test_publish_rejected_after_create_is_unknown(env, stage):
    # 混合批中公开页 403 等：建文档之后已有写入，一律 Unknown，调用方不得重做。
    cfg, batch = env
    stub = Stub(reject=stage)
    assert a.publish(batch, False, config=cfg, transport=stub) == a.Unknown(_STAGE[stage], "rejected：已有写入，不得重做")
    assert stub.writes[-1][0] == stage


def test_publish_verify_mismatch_is_unknown(env):
    cfg, batch = env
    stub = Stub()
    original = stub.request

    def wrong(method, path, **kwargs):
        if method == "GET" and path.endswith("/public"):
            return {"permission_public": {"link_share_entity": "off", "external_access_entity": "closed"}}
        return original(method, path, **kwargs)

    stub.request = wrong
    assert a.publish(batch, False, config=cfg, transport=stub) == a.Unknown("verify", "permission：已有写入，不得重做")


@pytest.mark.parametrize("test", [1, 0, "yes", None])
def test_publish_test_must_be_bool(env, test):
    cfg, batch = env
    stub = Stub()
    assert a.publish(batch, test, config=cfg, transport=stub) == a.Failed("prepare", "material")
    assert stub.calls == []


def test_client_token_differs_between_test_and_formal(env):
    cfg, batch = env
    tokens = {}
    for test in (True, False):
        stub = Stub()
        original = stub.request
        seen = []

        def capture(method, path, *, query, body, original=original, seen=seen):
            if "client_token" in query:
                seen.append(query["client_token"])
            return original(method, path, query=query, body=body)

        stub.request = capture
        assert isinstance(a.publish(batch, test, config=cfg, transport=stub), a.Link)
        tokens[test] = seen
    assert tokens[True] and not set(tokens[True]) & set(tokens[False])


def test_publish_outlet_checks_joined_body_across_chunks(env):
    cfg, _ = env
    label = "政策 1 · 标签 1 · 政策内容　"
    lead = "政策原文" + "甲" * (995 - len(label) - len("政策原文"))
    texts = ("活动原文", "数量原文", lead + _SECRET, "场景原文", "标签原文")
    body = "\n".join(texts)
    group = {f: SourceExcerpt(start=body.index(v), text=v) for f, v in zip(a._FIELDS, texts)}
    batch = a.PublishBatch("v1", date(2030, 1, 1), "区域甲", body, (a.ArchivePolicy("定向政策", (group,)),), True)
    _, blocks, _ = a._compose(batch, cfg, (), "")
    assert not any(_SECRET in b for b in blocks) and _SECRET in "".join(blocks)  # 确实跨了分块边界
    stub = Stub()
    assert a.publish(batch, False, config=cfg, transport=stub,
                     guard=a.OutletGuard((_SECRET,))) == a.Failed("prepare", "outlet")
    assert stub.calls == []


def test_publish_read_failure_before_write_is_failed(env):
    cfg, batch = env
    stub = Stub(read_fail=True)
    assert a.publish(batch, False, config=cfg, transport=stub) == a.Failed("prepare", "targets")
    assert stub.writes == []


def test_publish_keeps_conservative_redaction_failure(env):
    cfg, batch = env
    # 摘录整段被遮盖（只剩邮件头）时保守失败（#168 的口径），不发出任何请求。
    body = "From: 某人\n" + batch.body
    shifted = tuple(replace(p, groups=tuple({f: SourceExcerpt(start=q.start + len("From: 某人\n"), text=q.text)
                                             for f, q in g.items()} for g in p.groups)) for p in batch.policies)
    stub = Stub()
    ok = a.publish(replace(batch, body=body, policies=shifted), False, config=cfg, transport=stub)
    assert isinstance(ok, a.Link)  # 头部本身不在摘录里时仍可发布
    header_quote = tuple(replace(p, groups=tuple({**g, "政策内容": SourceExcerpt(start=0, text="From: 某人")}
                                                 for g in p.groups)) for p in shifted)
    stub = Stub()
    assert a.publish(replace(batch, body=body, policies=header_quote), False, config=cfg,
                     transport=stub) == a.Failed("prepare", "material")
    assert stub.calls == []


def test_publish_outlet_blocks_full_credential(env, caplog):
    cfg, batch = env
    # 应判红：凭据完整值出现在正文时不发、记日志（遮盖层不认识这个值，只有出口比对能拦）。
    texts = ("活动原文", "数量原文", "政策原文" + _SECRET, "场景原文", "标签原文")
    body = "\n".join(texts)
    group = {f: SourceExcerpt(start=body.index(v), text=v) for f, v in zip(a._FIELDS, texts)}
    policies = tuple(a.ArchivePolicy(k, (group,)) for k in a._ROUTES)
    stub = Stub()
    guard = a.OutletGuard((_SECRET,))
    result = a.publish(replace(batch, body=body, policies=policies), False, config=cfg, transport=stub, guard=guard)
    assert result == a.Failed("prepare", "outlet")
    assert stub.calls == []
    assert "archive_outlet_blocked" in caplog.text and _SECRET not in caplog.text
    # 对照：同一批不含该值时照常发布。
    assert isinstance(a.publish(batch, False, config=cfg, transport=Stub(), guard=guard), a.Link)


def test_outlet_guard_full_value_only():
    guard = a.outlet_guard(Config({"MINGDAO_PASSWORD": "pw-synthetic-123456", "MINGDAO_APP_ID": "appid-1",
                                   "ANTHROPIC_MODEL": "model"}))
    assert guard.blocked("前缀 pw-synthetic-123456 后缀")
    assert not guard.blocked("pw-synth")            # 不做片段匹配
    assert not guard.blocked("链接 appid-1/row/1")   # 编号不按凭据比对
