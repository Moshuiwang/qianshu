"""关键词判定、档位配置、IMAP 头部区间读取、解析接线（合成数据）。"""

from datetime import datetime, timezone

import re

import pytest

from qianshu.approval.judge import judge_reply, judge_text
from qianshu.approval.parsing import PipelineParser
from qianshu.config import ApprovalSettings, ConfigError, approval_config
from qianshu.mail.imap import INDEX_QUERY, INDEX_SECTION, MailError, ReadOnlyMailbox
from qianshu.mail.message import headers, in_reply_to, sent_at


@pytest.mark.parametrize("text, approved", [
    ("同意", True), ("同意，但请注意开始日期", True), ("同 意", True), ("ＯＫ，同意", True),  # G673 撤白名单：含「同意」且无否定即同意
    ("不同意", False), ("未同意", False), ("没同意", False), ("暂不同意", False), ("不能同意", False),
    ("无法同意", False), ("同意吗？", False), ("是否同意", False), ("同不同意", False),
    ("不 同意", False), ("OK", False), ("可以", False), ("没问题", False), ("", False),
])
def test_keyword_rule(text, approved):
    assert judge_text(text)[0] is approved


def test_reply_cut_uses_authored_part_only():
    body = "同意\n\n在 2026年12月1日，申请人 写道：\n> 是否同意？"
    verdict = judge_reply((("text/plain", body),))
    assert verdict.approved and verdict.authored == "同意"


def test_html_only_reply_needs_cut():
    verdict = judge_reply((("text/html", "<div data-x='1'>同意</div>"),))
    assert not verdict.approved and verdict.authored is None


def test_every_visible_part_must_be_cut():
    """审核 P1-2 改判：纯文本段与 HTML 段一起判，任一段切不准就不算同意。"""
    verdict = judge_reply((("text/plain", "同意"), ("text/html", "<div data-x='1'>同意</div>")))
    assert not verdict.approved


def test_every_plain_part_must_agree():
    verdict = judge_reply((("text/plain", "同意"), ("text/plain", "不同意")))
    assert not verdict.approved


NEW_FORMAT = "同意\n\n---- 回复的原邮件 ----\n| 发件人 | 合成配置人 |\n申请正文第一行\n请领导审批\n"


def test_new_client_divider_cuts_unprefixed_quote():
    verdict = judge_reply((("text/plain", NEW_FORMAT),))
    assert verdict.approved and verdict.authored == "同意"


def test_agree_after_new_divider_is_not_approval():
    text = "收到，再看看\n---- 回复的原邮件 ----\n请领导同意以下政策\n同意"
    verdict = judge_reply((("text/plain", text),))
    assert not verdict.approved and verdict.authored == "收到，再看看"


def test_new_divider_with_empty_authored_is_not_approval():
    assert not judge_reply((("text/plain", "---- 回复的原邮件 ----\n同意"),)).approved


def test_other_dividers_still_need_quote_prefix():
    from qianshu.mail.message import authored_reply
    assert authored_reply("text/plain", "同意\n-----原始邮件-----\n未加引用的原文") is None


# ---------- 配置 ----------

def _write(tmp_path, text, name="approval.env"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


BASE = ("QIANSHU_APPROVAL_OWNER_ADDRESS=owner@example.com\n"
        "QIANSHU_APPROVAL_STATE_PATH=/tmp/x.sqlite3\n")


def test_default_is_off(tmp_path):
    assert approval_config(tmp_path / "missing.env").mode == "off"


def test_live_requires_watermark(tmp_path):
    with pytest.raises(ConfigError):
        approval_config(_write(tmp_path, "QIANSHU_APPROVAL_MODE=live\n" + BASE))
    settings = approval_config(_write(tmp_path, "QIANSHU_APPROVAL_MODE=live\n" + BASE
                                      + "QIANSHU_APPROVAL_LIVE_SINCE=2026-12-05T00:00:00Z\n"))
    assert settings.live_since == datetime(2026, 12, 5, tzinfo=timezone.utc)
    assert settings.daily_parse_limit == 30
    assert "owner@" not in repr(settings)


def test_test_mode_requires_targets(tmp_path):
    with pytest.raises(ConfigError):
        approval_config(_write(tmp_path, "QIANSHU_APPROVAL_MODE=test\n" + BASE))
    settings = approval_config(_write(tmp_path, "QIANSHU_APPROVAL_MODE=test\n" + BASE
                                      + "QIANSHU_APPROVAL_TARGETS=<a@example.com>, <b@example.com>\n"))
    assert settings.targets == ("<a@example.com>", "<b@example.com>")


def test_dryrun_defaults(tmp_path):
    settings = approval_config(_write(tmp_path, "QIANSHU_APPROVAL_MODE=dryrun\n" + BASE
                                      + "QIANSHU_APPROVAL_DRILL_DIR=/tmp/drill\n"))
    assert (settings.replay_days, settings.replay_limit, settings.targets) == (365, 100, ())


@pytest.mark.parametrize("trial_line", ["MAIL_TRIAL_RECEIVE_ENABLED=true", "MAIL_TRIAL_CARD_ENABLED=yes",
                                        "MAIL_TRIAL_CREATE_ENABLED=true"])
def test_refuses_when_trial_switch_on(tmp_path, trial_line):
    text = "QIANSHU_APPROVAL_MODE=dryrun\nQIANSHU_APPROVAL_DRILL_DIR=/tmp/d\n" + BASE
    with pytest.raises(ConfigError, match="050"):
        approval_config(_write(tmp_path, text + trial_line + "\n"))
    with pytest.raises(ConfigError, match="050"):
        approval_config(_write(tmp_path, text), trial_path=_write(tmp_path, trial_line + "\n", "trial.env"))
    off = approval_config(_write(tmp_path, "QIANSHU_APPROVAL_MODE=off\n" + trial_line + "\n"))
    assert off.mode == "off"


@pytest.mark.parametrize("line", ["QIANSHU_APPROVAL_MODE=on", "QIANSHU_APPROVAL_TYPO=1",
                                  "QIANSHU_APPROVAL_TARGETS=not-an-id", "QIANSHU_APPROVAL_DAILY_PARSE_LIMIT=0"])
def test_invalid_values_rejected(tmp_path, line):
    text = "QIANSHU_APPROVAL_MODE=test\nQIANSHU_APPROVAL_TARGETS=<a@example.com>\n" + BASE
    if line.startswith("QIANSHU_APPROVAL_MODE") or line.startswith("QIANSHU_APPROVAL_TARGETS"):
        text = text.replace(text.split("\n")[0 if "MODE" in line else 1], line)
    else:
        text += line + "\n"
    with pytest.raises(ConfigError):
        approval_config(_write(tmp_path, text))


def test_settings_type():
    assert ApprovalSettings(mode="off").mode == "off"


# ---------- IMAP 头部区间 ----------

class _Conn:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def uid(self, *args):
        self.calls.append(args)
        return "OK", self.data


def _lit(seq, uid, raw, uid_after=False):
    head = f"{seq} (" + ("" if uid_after else f"UID {uid} ") + f"BODY[{INDEX_SECTION}] {{{len(raw)}}}"
    return [(head.encode(), raw), (f" UID {uid})" if uid_after else ")").encode()]


def test_header_range_reads_peek_without_search():
    raw = b"Message-ID: <x@example.com>\r\n\r\n"
    conn = _Conn([*_lit(1, 5, raw), *_lit(2, 9, raw, uid_after=True)])
    rows = ReadOnlyMailbox(conn).header_range(5, 10)
    assert rows == [(5, raw), (9, raw)]
    assert conn.calls == [("FETCH", "5:10", INDEX_QUERY)] == [("FETCH", "5:10", "(UID BODY.PEEK[HEADER])")]


@pytest.mark.parametrize("data", [
    [(b"1 (UID 50 BODY[HEADER] {2}", b"ab"), b")"],   # 区间外
    [(b"1 (BODY[HEADER] {2}", b"ab"), b")"],          # 缺 UID
    [(b"1 (UID 5 BODY[HEADER] {3}", b"ab"), b")"],    # 长度不符
    [(b"1 (UID 5 BODY[HEADER.FIELDS (MESSAGE-ID)] {2}", b"ab"), b")"],   # 不是完整头部
    [(b"1 (UID 5 BODY[TEXT] {2}", b"ab"), b")"],      # 不是头部
    [b"garbage"],
])
def test_header_range_rejects_bad_shapes(data):
    with pytest.raises(MailError):
        ReadOnlyMailbox(_Conn(data)).header_range(1, 10)


def test_header_range_empty_and_invalid_interval():
    assert ReadOnlyMailbox(_Conn([None])).header_range(1, 3) == []
    with pytest.raises(MailError):
        ReadOnlyMailbox(_Conn([])).header_range(4, 3)


def test_header_helpers():
    message = headers(b"In-Reply-To: <a@example.org>\r\nDate: Tue, 01 Dec 2026 10:00:00 +0800\r\n\r\n")
    assert in_reply_to(message) == "<a@example.org>"
    assert sent_at(message) == datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    assert in_reply_to(headers(b"In-Reply-To: <a@example.org> <b@example.org>\r\n\r\n")) is None
    assert sent_at(headers(b"Date: garbage\r\n\r\n")) is None


# ---------- 解析接线 ----------

class _Policy:
    def __init__(self, country):
        self.draft = object()
        self.field_results = {"country": type("R", (), {"value": country, "needs_confirmation": False})()}


def test_pipeline_parser_captures_review():
    def make(on_review, today):
        assert today == datetime(2026, 12, 1).date()

        def run(application):
            assert application.text == "正文"
            drafts = [_Policy("甲国"), _Policy("甲国")]
            on_review(drafts, ("p1", "p2"), False)
        return run
    parsed = PipelineParser(make).parse("正文", datetime(2026, 12, 1).date())
    assert parsed.drafts == ("p1", "p2") and parsed.country == "甲国" and parsed.failure is None


def test_pipeline_parser_failures():
    today = datetime(2026, 12, 1).date()
    assert PipelineParser(lambda cb, t: (lambda app: None)).parse("x", today).failure == "解析不完整"
    # 0.6.4（G684）：需人工核对全文不再整封拦下，照常带回政策，提示写进 hints。
    full = PipelineParser(lambda cb, t: (lambda app: cb([], ("p",), True))).parse("x", today)
    assert full.failure is None and full.drafts == ("p",) and full.hints[0].startswith("解析提示：结构存疑")
    assert PipelineParser(lambda cb, t: (lambda app: cb([], (), True))).parse("x", today).failure == "没有解析出政策"

    def boom(cb, t):
        def run(app):
            raise ValueError
        return run
    assert PipelineParser(boom).parse("x", today).failure == "解析异常"


# ---------- 遮盖 ----------

def test_forwarded_header_block_keeps_text_masks_addresses():
    text = ("请领导审批\n---- 转发邮件 ----\n发件人：合成申请人 <a.person@example.org>\n"
            "发送时间：2026-12-01 10:00\n收件人：甲 <x@example.org>; 乙 <y@example.org>;\n"
            "    丙 <z@example.org>; 丁 <w@example.org>\n抄送：合成名单一, 合成名单二\n主题：合成政策申请\n\n"
            "政策正文：充值 30 天送 3 天，联系 info@example.org")
    out = _intact(text)
    assert "合成申请人 <[邮箱已遮盖]>" in out and "政策正文：充值 30 天送 3 天" in out
    assert _intact("To all users: 充值送天数") == "To all users: 充值送天数"


def test_shift_to_today_keeps_duration():
    from qianshu.approval.ports import shift_to_today
    start, end, days = shift_to_today("2026-06-01", "2026-06-30", datetime(2026, 12, 10).date())
    assert (start, end, days) == ("2026-12-10", "2027-01-08", 192)


def _intact(body):
    """G635 回归：只遮邮箱地址，其余正文（含显示名、短句、名单续行）一字不改。"""
    from qianshu.approval.redact import EMAIL_MASK, redact
    out = redact(body)
    assert "@" not in out
    assert out.split(EMAIL_MASK) == re.split(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", body)
    return out
