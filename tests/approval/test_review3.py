"""第三轮审核（astra / Fable 复核 ad46f01）：改「列举坏情况」为「只放行确认安全的情况」。每项先在 ad46f01 上判红。"""

from email import message_from_string, policy

import re

import pytest
from approval_fakes import World, item

from qianshu.approval.judge import judge_reply
from qianshu.approval.ports import Built, Mismatch, NotBuilt

D = "---- 回复的原邮件 ----"
PLAIN = f"同意\n{D}\n合成原文"
QUOTE = f"<div>{D}</div><div>合成原文</div>"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# ---------- B：HTML 白名单 ----------

@pytest.mark.parametrize("html", [
    "<p>同意</p><blockquote>合成原文</blockquote><p>更正：不同意</p>",            # astra：引文结束后恢复的正文
    f"<div>同意</div><div>回复的原邮件中，第二项不同意</div>{QUOTE}",          # astra：假标记
    f"<div>{D}</div><div>不同意</div><div>同意</div>{QUOTE}",                  # 假标记在前
    f"<div>同意，关于回复的原邮件第二条不同意</div>{QUOTE}",
    f"<div><span style='display:none'>不</span>同意</div>{QUOTE}",
    f"<body><title>不</title><div>同意</div>{QUOTE}</body>",                    # Fable：body 里的 title
    f"<title>不</title><div>同意</div>{QUOTE}",                                 # 无显式 head 的 title
    f"<body><div>同意</div><head>但不同意第二条</head>{QUOTE}</body>",          # Fable：body 里的 head
    f"<div>同意<input value='不同意'></div>{QUOTE}",                            # Fable：input value
    f"<div>同意<img alt='不同意'></div>{QUOTE}",                                # Fable：alt
    f"<div>同意<span title='不同意'></span></div>{QUOTE}",                      # Fable：title 属性
    f"<div>同意</div><style>但不同意{QUOTE}",                                  # 未闭合 style 吞掉标记
    "<div>同意</div>",                                                           # 无标记
    "<div></div>",
])
def test_html_whitelist_rejects(html):
    # 0.6.3 J1（G673）：HTML 段只在没有纯文本段时用来切新写部分，隐藏内容检查也只在此时生效，故改为只给 HTML 段。
    verdict = judge_reply((("text/html", html),))
    assert not verdict.approved, verdict.reason


def test_html_only_agree_with_extra_text_is_approved():
    # 0.6.3 J1（G673）：撤掉白名单：新写部分含「同意」、无否定即同意，附带文字交人工在提交前核对。
    assert judge_reply((("text/html", f"<div>同意</div><div>但需先核实金额</div>{QUOTE}"),)).approved


@pytest.mark.parametrize("html", [
    f"<html><head><title></title><style>p{{}}</style></head><body><div class='x' data-a='1' style='c'>同意"
    f"</div>{QUOTE}</body></html>",
    "<div>同意</div><blockquote>合成原文 是否同意</blockquote>",
    f"<div>同意<!--不同意--></div><script>不同意</script>{QUOTE}",                # 注释、script 剔除
    f"<div>同意<img src='cid:x' alt=''></div>{QUOTE}",
])
def test_html_whitelist_accepts(html):
    verdict = judge_reply((("text/plain", PLAIN), ("text/html", html)))
    assert verdict.approved, verdict.reason


# ---------- C → G635：原遮盖白名单用例改为回归（正文完整，地址已遮） ----------

NAMES = ", ".join(f"Example Team {i}" for i in range(8))


@pytest.mark.parametrize("body", [
    "请审批\n收件人：合成配置组\n仅限新用户\n\n政策名称：十二月优惠",
    f"请审批\n抄送：\n\n{NAMES}\n\n主题：续期\n\n政策正文",
    "发件人：合成甲\n主题：申请\n收件人：合成乙\n甲国充值30元送3天\n\n其他内容：x",
    "发件人：合成甲\n收件人：合成乙\n主题：申请\n各位好，申请如下\n政策一：充值送3天",
    "---- 转发的原邮件 ----\n| 发件人 | 合成甲 |\n| 收件人 | 合成乙 |\n合成丙\n\n| 主题 | 申请 |\n\n正文",
    "| 收件人 | 合成乙 |\n\n合成丙\n\n| 主题 | 申请 |\n\n正文",
    "请审批\n收件人：合成乙\n各位好，申请…\n\n正文",
    "请审批\n发件人：合成甲 <a@example.org>\n发送时间：2026-01-01\n收件人：合成乙；\n 合成丙\n"
    "抄送：合成丁\n主题：申请\n\n各位好，政策一：充值送3天",
])
def test_redaction_regression_body_intact(body):
    _intact(body)


# ---------- D：附件文件名用标准库解析 ----------

def test_rfc2231_split_filename_is_attachment():
    from qianshu.approval.mailbox import unparsed_parts
    plain = [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"7BIT", b"10", b"1"]
    split = plain[:7] + [b"3", b"NIL", [b"INLINE", [b"FILENAME*0*", b"utf-8''part-", b"FILENAME*1*", b"two.txt"]]]
    heads = {
        "1": "Content-Type: text/plain; charset=utf-8\n\n",
        "2": "Content-Type: text/plain; charset=utf-8\nContent-Disposition: inline;\n"
             " filename*0*=utf-8''part-; filename*1*=two.txt\n\n",
    }
    read = lambda section: message_from_string(heads[section], policy=policy.default)  # noqa: E731
    assert unparsed_parts([plain, split, b"MIXED"], read) == (("text/plain", 10),)


def test_body_reader_and_walker_share_predicate():
    from qianshu.mail.message import is_body_text
    named = message_from_string("Content-Type: text/plain\nContent-Disposition: inline;\n"
                                " filename*0*=utf-8''a; filename*1*=b.txt\n\n", policy=policy.default)
    plain = message_from_string("Content-Type: text/html\n\n", policy=policy.default)
    assert not is_body_text(named) and is_body_text(plain)


# ---------- E：停写后逐条公告也算收尾 ----------

class Crash(BaseException):
    pass


def test_stop_write_announced_items_count_as_finished(world):
    """首条回读不一致置停写，余项逐条公告不建；在申请完成标记落盘前重启，不再补报「本批未处理完」。"""
    world.mingdao.items = [item("1", "甲国-一"), item("2", "甲国-二")]
    world.mingdao.readback_result = Mismatch(("gift_days",))
    original = world.ledger.finish_application

    def crash(*args):
        raise Crash
    world.ledger.finish_application = crash
    world.mail.application("<app1@example.org>")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    with pytest.raises(Crash):
        world.run()
    assert any("停写位" in why for e in world.reporter.of(NotBuilt) for _, why in e.reasons)
    world.ledger.finish_application = original
    before = len(world.reporter.events)
    world.restart()
    world.run()
    assert not [e for e in world.reporter.events[before:] if isinstance(e, NotBuilt)]
    assert world.mingdao.count("create") == 1 and not world.reporter.of(Built)


def test_unannounced_item_still_reported_after_restart(world):
    """反向：本批有条目既无发送记录也未公告（建单前中断），重启后照常补报。"""
    world.mingdao.items = [item("1", "甲国-一"), item("2", "甲国-二")]
    original = world.archive.publish

    def crash(*args):
        raise Crash
    world.archive.publish = crash
    world.mail.application("<app1@example.org>")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    with pytest.raises(Crash):
        world.run()
    world.archive.publish = original
    world.restart()
    world.run()
    assert [e for e in world.reporter.of(NotBuilt) if "需人工核对" in e.reasons[0][1]]


# ---------- A：G628 同意白名单 ----------

from qianshu.approval.judge import judge_text  # noqa: E402


@pytest.mark.parametrize("text", ["可以", "OK", "没问题"])
def test_whitelist_uncertain(text):
    assert judge_text(text)[0] is False


@pytest.mark.parametrize("text", ["金额无误的话我就同意", "同意，但价格改为五", "同意 xxx", "同意建单", "好的，同意"])
def test_agree_with_extra_text_now_agrees(text):
    # 0.6.3 J1（G673）：撤掉 G628 白名单后，含「同意」且不含否定 / 疑问 / 条件词即判同意（原为不确定）。
    assert judge_text(text)[0] is True


@pytest.mark.parametrize("text", ["同意", "同意。", "同意，谢谢", "甲总，您好，同意，辛苦了", "Hi, 同意 谢谢"])
def test_whitelist_agree(text):
    assert judge_text(text)[0] is True


def test_whitelist_applies_to_reply():
    assert judge_reply((("text/plain", f"同意，但价格改为五\n{D}\n合成原文"),)).approved  # 0.6.3 J1（G673）：原为不同意
    assert judge_reply((("text/plain", f"同意，谢谢\n{D}\n合成原文"),)).approved


# ---------- C 主题收尾 → G635：逻辑已删，原正反例改为回归 ----------

STD = "请审批\n---- 转发的原邮件 ----\n发件人：合成甲 <a@example.org>\n发送时间：2026-01-01\n收件人：合成乙；合成丙\n"


@pytest.mark.parametrize("tail", [
    "抄送：合成丁\n主题：合成申请\n各位好：\n政策一：充值送3天",
    "主题：合成申请\n合成戊；合成己\n正文",
    "主题：合成申请\n合成戊 <e@example.org>\n正文",
    "主题：合成申请\n抄送：\n正文",
    "主题：合成申请\n\n正文一段\n发件人：合成庚\n正文",
    "主题：合成申请\n\n正文一段\nSent: 2026-01-02\n正文",
])
def test_subject_cases_regression(tail):
    _intact(STD + tail)


def _intact(body):
    """G635 回归：只遮邮箱地址，其余正文（含显示名、短句、名单续行）一字不改。"""
    from qianshu.approval.redact import EMAIL_MASK, redact
    out = redact(body)
    assert "@" not in out
    assert out.split(EMAIL_MASK) == re.split(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", body)
    return out
