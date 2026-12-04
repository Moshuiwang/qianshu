"""第四轮（astra 复核 1403c4d 的 P1 + Fable P2 + 守望者 G635）。每项先在 1403c4d 上判红。"""

import logging
from email import message_from_string, policy

import pytest
from approval_fakes import World

from qianshu.approval.judge import judge_reply, judge_text
from qianshu.approval.redact import redact

D = "---- 回复的原邮件 ----"
PLAIN = f"同意\n{D}\n合成原文"
QUOTE = f"<div>{D}</div><div>合成原文</div>"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# ---------- 1. 只有 HTML、没有纯文本段：一律切不准 ----------

def test_html_only_reply_hidden_content_is_uncut():
    html = "<div>同意<img alt='但不含续费' src='cid:note'></div><blockquote>合成原文</blockquote>"
    verdict = judge_reply((("text/html", html),))
    assert not verdict.approved and "切不准" in verdict.reason  # astra


@pytest.mark.parametrize("html", [
    "<div>同意</div><blockquote>合成原文</blockquote>",
    f"<div>同意</div>{QUOTE}",
])
def test_html_only_reply_is_cut_by_html(html):
    # 0.6.3 J1（G673）：没有纯文本段时用 HTML 段切新写部分（原为一律切不准）。
    assert judge_reply((("text/html", html),)).approved


# ---------- 2. HTML 头部 / title / CSS content ----------

@pytest.mark.parametrize("html", [
    f"<html><head>不同意第二项</head><body><div>同意</div>{QUOTE}</body></html>",                 # astra
    f"<html><head><title>合成主题</title></head><body><div>同意</div>{QUOTE}</body></html>",       # 显式 title 有字
    f"<html><head><style>div::after{{content:'不同意'}}</style></head><body><div>同意</div>{QUOTE}</body></html>",
    f"<style>p {{ CONTENT : '但' }}</style><div>同意</div>{QUOTE}",
])
def test_html_head_text_or_css_content_is_uncut(html):
    # 0.6.3 J1（G673）：隐藏内容检查只在没有纯文本段时生效。
    assert not judge_reply((("text/html", html),)).approved
    assert judge_reply((("text/plain", PLAIN), ("text/html", html))).approved


def test_html_empty_head_and_plain_style_still_pass():
    html = f"<html><head><title> </title><style>p{{margin:0}}</style></head><body><div>同意</div>{QUOTE}</body></html>"
    assert judge_reply((("text/plain", PLAIN), ("text/html", html))).approved


# ---------- 3. 同意白名单再收紧 ----------

@pytest.mark.parametrize("text", ["请王总同意", "❌ 同意", "× 同意", "同意 ✅", "同意😀", "请王总，同意", "谢谢同意"])
def test_whitelist_stricter_rejects(text):
    # 0.6.3 J1（G673）：撤掉白名单后这些都含「同意」且无否定词，判同意（原为不确定）。
    assert judge_text(text)[0] is True


@pytest.mark.parametrize("text", ["张总好，同意，谢谢", "王总：\n同意", "您好，同意！", "同意～", "Hi, 同意。谢谢", "同意、辛苦了"])
def test_whitelist_stricter_accepts(text):
    assert judge_text(text)[0] is True, text


# ---------- 4. 附件遍历：multipart 容器上的附件标记 ----------

def _mime(text):
    return message_from_string(text, policy=policy.default)


def test_attachment_on_multipart_container_covers_subtree():
    from qianshu.approval.mailbox import unparsed_parts
    plain = [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"7BIT", b"10", b"1"]
    html = [b"TEXT", b"HTML", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"7BIT", b"20", b"1"]
    attached = [plain, html, b"ALTERNATIVE", [b"BOUNDARY", b"x"], [b"ATTACHMENT", [b"FILENAME", b"terms.txt"]], b"NIL"]
    heads = {
        "1": "Content-Type: text/plain; charset=utf-8\n\n",
        "2": "Content-Type: multipart/alternative; boundary=x\nContent-Disposition: attachment; filename=terms.txt\n\n",
        "2.1": "Content-Type: text/plain; charset=utf-8\n\n",
        "2.2": "Content-Type: text/html; charset=utf-8\n\n",
    }
    found = unparsed_parts([plain, attached, b"MIXED"], lambda section: _mime(heads[section]))
    assert found and found[0][0] == "multipart/alternative"


def test_container_filename_only_in_mime_header():
    """容器的文件名只在 MIME 头（RFC 2231 分段）里，BODYSTRUCTURE 未带：同样按附件。"""
    from qianshu.approval.mailbox import unparsed_parts
    plain = [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"7BIT", b"10", b"1"]
    container = [plain, plain, b"ALTERNATIVE"]
    heads = {
        "1": "Content-Type: text/plain\n\n",
        "2": "Content-Type: multipart/alternative; boundary=x\nContent-Disposition: inline;\n"
             " filename*0*=utf-8''a; filename*1*=b.txt\n\n",
        "2.1": "Content-Type: text/plain\n\n", "2.2": "Content-Type: text/plain\n\n",
    }
    assert unparsed_parts([plain, container, b"MIXED"], lambda section: _mime(heads[section]))


# ---------- G635：遮盖只遮地址 ----------

@pytest.mark.parametrize("body", [
    "请审批\n收件人：合成配置组\n仅限新用户，不含续费\n\n政策名称：十二月优惠",                 # astra #11
    "请审批\n抄送：合成甲；\n\n合成乙；合成丙\n主题：续期\n\n政策正文",                         # astra #6
    "请审批\n收件人：合成配置组\n仅限充值金额<100元的用户\n\n政策名称：十二月优惠",             # 单个 < 不是地址
    "发件人：合成甲\n主题：申请\n收件人：合成乙\n甲国充值30元送3天\n\n其他内容：x",
    "| 收件人 | 合成乙 |\n\n合成丙\n\n| 主题 | 申请 |\n\n正文",
    "政策期间\nFrom: 2026-01-01\nTo: 2026-03-01\n赠送 3 天",
])
def test_redact_keeps_body_text_intact(body):
    assert redact(body) == body  # 没有邮箱地址：正文一字不改


def test_redact_masks_only_addresses():
    body = "发件人：合成甲 <a.b@example.org>\n抄送：合成乙 <c@example.org>; d_e@example.co\n正文 x@y.example 结束"
    out = redact(body)
    assert "@" not in out
    assert out == ("发件人：合成甲 <[邮箱已遮盖]>\n抄送：合成乙 <[邮箱已遮盖]>; [邮箱已遮盖]\n"
                   "正文 [邮箱已遮盖] 结束")


def test_short_restrictions_reach_parser_intact(world):
    body = "请审批\n收件人：合成配置组 <cfg@example.org>\n仅限新用户，不含续费\n\n政策名称：十二月优惠"
    world.mail.application("<app1@example.org>", text=body)
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.run()
    [parsed] = world.parser.calls
    assert "仅限新用户，不含续费" in parsed and "合成配置组" in parsed and "cfg@example.org" not in parsed


# ---------- G635 条件 2：出口不带显示名、不带申请正文 ----------

def test_display_names_never_in_reports_or_logs(world, caplog):
    from qianshu.approval.ports import Failed
    caplog.set_level(logging.DEBUG)
    body = "请审批\n发件人：合成显示名甲 <a@example.org>\n抄送：合成显示名乙\n\n合成正文独有句"
    world.mingdao.items = [__import__("approval_fakes").item("1", "甲国-一"), __import__("approval_fakes").item("2", "甲国-二")]
    world.mingdao.create_result = Failed("合成失败")
    world.mail.application("<app1@example.org>", text=body)
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.mail.application("<app2@example.org>", text=body)
    world.mail.reply("<rep2@example.com>", "<app2@example.org>", "不同意")
    world.run(times=2)
    assert world.reporter.events
    dumped = repr(world.reporter.events) + caplog.text
    for secret in ("合成显示名甲", "合成显示名乙", "合成正文独有句", "a@example.org"):
        assert secret not in dumped
