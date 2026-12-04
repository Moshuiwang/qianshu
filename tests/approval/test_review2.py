"""第二轮审核（astra 复核 4916759）10 项与 S-0-8 HTML 前缀核对的回归用例；每项先在 4916759 上判红。"""

import sqlite3
from datetime import timedelta

import pytest
from email import message_from_string, policy
from approval_fakes import T0, World, item

from qianshu.approval.judge import judge_reply, judge_text
from qianshu.approval.ports import Built, Mode, NotApproved, NotBuilt, Parsed, Plan, TEST_PREFIX

DIV = "\n\n---- 回复的原邮件 ----\n合成原文\n"


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _html(authored: str, attrs: str = "") -> str:
    return (f"<html><head><style>p{{}}</style></head><body><div{attrs}><p>{authored}</p></div>"
            "<div><p>---- 回复的原邮件 ----</p><p>合成原文</p></div></body></html>")


# ---------- S-0-8：HTML 段只做前缀一致核对 ----------

def test_html_with_unknown_attrs_and_tags_still_matches():
    html = ("<html><body><div id='zwx-mail-body' class='x_foo' data-mark='1'><p class='MsoNormal'>同意"
            "<o:p></o:p></p><table><colgroup><col></colgroup><tr><td></td></tr></table></div>"
            "<div><span>---- 回复的原邮件 ----</span></div><blockquote>是否同意？</blockquote></body></html>")
    verdict = judge_reply((("text/plain", "同意" + DIV), ("text/html", html)))
    assert verdict.approved, verdict.reason


def test_html_quote_start_counts_as_marker():
    html = "<div>同意</div><blockquote type='cite'>原文 是否同意</blockquote>"
    plain = "同意\n\n在 2026年12月1日，申请人 写道：\n> 原文 是否同意"
    assert judge_reply((("text/plain", plain), ("text/html", html))).approved


@pytest.mark.parametrize("html, reason", [
    (_html("暂不同意"), "不一致"),
    (_html("同意，另外金额核实后才同意"), "不一致"),             # #2：HTML 只写的条件
    ("<div>同意</div><div>附言一行</div><div>---- 回复的原邮件 ----</div>", "不一致"),
    ("<div>同意</div><p>原文没有标记</p>", "认不准"),   # 第三轮 B：无标记无引文
    ("<script>同意</script>", "认不准"),
])
def test_html_prefix_mismatch_is_uncut(html, reason):
    verdict = judge_reply((("text/plain", "同意" + DIV), ("text/html", html)))
    assert not verdict.approved and reason in verdict.reason


def test_plain_agree_html_conditional_only_in_html():
    """#2：纯文本写同意、HTML 写「金额核实后才同意」→ 不放行。"""
    verdict = judge_reply((("text/plain", "同意" + DIV), ("text/html", _html("金额核实后才同意"))))
    assert not verdict.approved


# ---------- #1 台账版本 ----------

def test_old_ledger_without_version_refused(tmp_path):
    from qianshu.approval.ledger import Ledger, LedgerVersionError
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE send (id INTEGER PRIMARY KEY, scope TEXT)")
    with pytest.raises(LedgerVersionError, match="台账版本不符，请换新路径"):
        Ledger(path)
    with sqlite3.connect(path) as db:
        assert [r[0] for r in db.execute("SELECT name FROM sqlite_master")] == ["send"]  # 旧表未被改动


def test_new_ledger_gets_version_and_reopens(tmp_path):
    from qianshu.approval.ledger import SCHEMA_VERSION, Ledger
    Ledger(tmp_path / "new.sqlite3").close()
    with sqlite3.connect(tmp_path / "new.sqlite3") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    Ledger(tmp_path / "new.sqlite3").close()


# ---------- #3 内嵌图片阈值 ----------

def test_image_threshold_from_data():
    from qianshu.approval.mailbox import unparsed_parts
    small_sig = [b"IMAGE", b"PNG", [b"NAME", b"logo.png"], b"<s1>", b"NIL", b"BASE64", b"2526"]
    mid = [b"IMAGE", b"PNG", [b"NAME", b"shot.png"], b"<s2>", b"NIL", b"BASE64", b"8802"]
    plain = [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"7BIT", b"10", b"1"]
    assert unparsed_parts([plain, small_sig, mid, b"MIXED"], _plain_mime) == (("image/png", 8802),)
    no_size = [b"IMAGE", b"GIF", b"NIL", b"NIL", b"NIL", b"BASE64", b"NIL"]
    assert unparsed_parts([plain, no_size, b"MIXED"], _plain_mime) == (("image/gif", 0),)  # 拿不准按业务图片


# ---------- #4 原始日期逐条绑定 ----------

def test_original_dates_bound_per_item(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.parser.result = Parsed(("草稿一", "草稿二"), country="甲国",
                                 original_dates=(("2026-06-01", "2026-06-30"), ("2026-07-01", "2026-07-31")))
    today = world.clock.value.date()
    wrong = item("1", TEST_PREFIX + "甲国-一", shift_days=(today - (T0.date().replace(month=7, day=1))).days,
                 original_start="2026-07-01", original_end="2026-07-31", draft_index=0)
    world.mingdao.plan = lambda *args: Plan((wrong,))
    world.mail.application("<app1@example.org>")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.run()
    assert world.mingdao.count("create") == 0
    assert "原始日期" in world.reporter.of(NotBuilt)[0].reasons[0][1]


def test_original_dates_match_per_item_builds(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.parser.result = Parsed(("草稿一",), country="甲国", original_dates=(("2026-06-01", "2026-06-30"),))
    world.mail.application("<app1@example.org>")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.run()
    assert world.mingdao.count("create") == 1


# ---------- #5 头部单封容错 ----------

def test_bad_header_is_skipped_and_watermark_advances(world):
    from qianshu.approval.mailbox import sync_index
    world.mail.application("<app1@example.org>")
    world.mail.folders["inbox"].messages[2] = (None, (), "<bad@example.org>")  # 头部读不出
    world.mail.application("<app3@example.org>")
    events = []
    sync_index(world.mail, world.ledger, events.append)
    assert world.ledger.folder_state("inbox")[1] == 4
    assert [r.uid for r in world.ledger.headers("inbox")] == [1, 3]
    assert len(events) == 1 and "头部读不出" in events[0].reasons[0][1]
    sync_index(world.mail, world.ledger, events.append)
    assert len(events) == 1


# ---------- #6 HTML 表格头：单元格换行出现的空行 ----------

def test_redact_table_cells_split_by_blank_lines():
    text = ("请审批\n\n发件人：\n\n合成甲\n\n收件人：\n\n合成乙\n\n合成丙\n\n抄送：\n\n合成丁\n\n"
            "主题：\n\n合成申请\n\n正文第一段")
    from qianshu.approval.redact import redact
    result = redact(text)
    out = result.text
    assert "正文第一段" in out
    # 第三轮 C 项：不确定的正文整封交人工、不出站（不解析、不存档、不汇报），遮盖结果仅供核对
    assert result.uncertain  # 第三轮 C 项：字段值为空且下一行是空行，判不确定（整封交人工）


# ---------- #7 没有分隔就判切不准 ----------

def test_plain_without_any_separator_is_uncut():
    verdict = judge_reply((("text/plain", "同意"),))
    assert not verdict.approved and "切不准" in verdict.reason


# ---------- #8 条件句泛化 ----------

@pytest.mark.parametrize("text", ["金额核实后才同意", "先确认再同意", "同意，前提是金额无误", "同意之后再说",
                                  "核对后再同意", "确认后同意"])
def test_generalized_conditionals(text):
    assert judge_text(text)[0] is False


# ---------- #9 NotApproved 只带固定原因 ----------

def test_not_approved_carries_no_authored_text(world):
    world.mode, world.targets = "test", ("<rep1@example.com>",)
    world.mail.application("<app1@example.org>")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>", "不同意，合成理由一段")
    world.run()
    [event] = world.reporter.of(NotApproved)
    assert event.authored is None and "合成理由" not in event.reason


# ---------- #10 G626：条目日期为空时回退对照端口同一记录的日期 ----------

def test_same_tag_null_dates_fall_back_to_comparison(tmp_path):
    from qianshu.approval.ports import Comparison, DrillSummary, FieldComparison
    world = World(tmp_path, mode="dryrun", live_since=None)
    world.mingdao.items = [item("1", "续期", existing_same_tag=(("rec-x", None, None),))]

    def compare(it):
        world.mingdao.calls.append(("compare", it.name))
        return Comparison("rec-x", (FieldComparison("start_date", "different", "2026-06-01", "2026-01-01"),
                                    FieldComparison("end_date", "different", "2026-06-30", "2026-01-31")))
    world.mingdao.compare_existing = compare
    when = T0 - timedelta(days=3)
    world.mail.application("<app1@example.org>", when=when)
    world.mail.reply("<rep1@example.com>", "<app1@example.org>", when=when)
    world.run()
    stats = world.reporter.of(DrillSummary)[0].stats
    assert stats["same_tag"] == {"blocked": 1, "renewal": 1, "overlap": 0, "undetermined": 0}


def test_mode_constant():
    assert Mode.TEST.value == "test" and Built


# ---------- #11 遮盖边界不确定：整封交人工 ----------

@pytest.mark.parametrize("body", [
    "请审批\n---- 转发邮件 ----\n发件人：合成甲\n收件人：合成乙\n主题：合成申请\n政策正文紧接在头部后面",
    "请审批\nFrom: 2026-01-01 起执行的合成政策\n充值三十天送三天",
])
def test_uncertain_redaction_goes_manual(world, body):
    world.mail.application("<app1@example.org>", text=body)
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.run()
    assert world.parser.calls == [] and world.mingdao.count("create") == 0
    assert world.reporter.of(NotBuilt)[0].reasons[0][1] == "遮盖边界不确定，交人工"


def test_certain_redaction_still_parses(world):
    body = "请审批\n---- 转发邮件 ----\n发件人：合成甲 <a@example.org>\n收件人：合成乙；\n    合成丙\n主题：合成\n\n正文"
    world.mail.application("<app1@example.org>", text=body)
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    world.run()
    assert len(world.parser.calls) == 1 and "合成丙" not in world.parser.calls[0]


# ---------- #12 带文件名的文本段按附件处理 ----------

def test_text_part_with_filename_is_attachment():
    from qianshu.approval.mailbox import unparsed_parts
    plain = [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"7BIT", b"10", b"1"]
    named = [b"TEXT", b"PLAIN", [b"CHARSET", b"utf-8"], b"NIL", b"NIL", b"7BIT", b"80", b"3", b"NIL",
             [b"INLINE", [b"FILENAME", b"rules.txt"]]]
    assert unparsed_parts([plain, named, b"MIXED"], _plain_mime) == (("text/plain", 80),)


# ---------- #13 收尾后不多报 ----------

class Crash(BaseException):
    pass


def test_recovery_does_not_report_partial_when_batch_complete(world):
    original = world.reporter.report

    def crash_on_built(event):
        original(event)
        if isinstance(event, Built):
            raise Crash
    world.reporter.report = crash_on_built
    world.mail.application("<app1@example.org>")
    world.mail.reply("<rep1@example.com>", "<app1@example.org>")
    with pytest.raises(Crash):
        world.run()
    world.reporter.report = original
    world.restart()
    world.run(times=2)
    assert not [e for e in world.reporter.of(NotBuilt) if "需人工核对" in e.reasons[0][1]]
    assert world.mingdao.count("create") == 1


def _plain_mime(section):
    """合成段头：普通正文段（无文件名）。"""
    return message_from_string("Content-Type: text/plain; charset=utf-8\n\n", policy=policy.default)
