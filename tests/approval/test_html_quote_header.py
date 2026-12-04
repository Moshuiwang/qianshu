"""0.6.3（G668）：HTML 段 blockquote 之前紧贴的一行「某某 <地址> 于 … 写道:」引文头，与纯文本侧一样切掉。

正例在 v0.6.2（7fc8be7）上判红；负例确认只在三条同时成立时才去掉这一行，其余规则不变。
"""

import json
from pathlib import Path

import pytest

from qianshu.approval.judge import judge_reply

D = "---- 回复的原邮件 ----"
PLAIN = f"同意\n{D}\n合成原文"
HEAD = "吴九 &lt;wujiu@example.com&gt; 于 2026年7月31日周五 04:09 写道:"
QUOTE = "<blockquote>合成原文</blockquote>"


def _judge(html: str, plain: str = PLAIN):
    return judge_reply((("text/plain", plain), ("text/html", html)))


# ---------- 正例 ----------

@pytest.mark.parametrize("html", [
    f"<div>同意</div><div>{HEAD}</div>{QUOTE}",
    f"<div>同意</div><div><br></div><div>{HEAD}<br></div><div><br></div>{QUOTE}",   # 中间只有空行
    f"<p>同意</p><p>钱七 &lt;qianqi@example.com&gt;于2026年7月2日 周四15:16写道：</p>{QUOTE}",  # 另一种真实空格位置
    f"<p>同意</p><p>Wu Jiu &lt;wujiu@example.com&gt;于2026年7月2日 周四15:16写道：</p>{QUOTE}",  # 英文名
    f"<p>同意</p><p>&lt;wujiu@example.com&gt;于2026年7月2日 周四15:16写道：</p>{QUOTE}",          # 不写姓名
])
def test_quote_header_before_blockquote_is_stripped(html):
    verdict = _judge(html)
    assert verdict.approved, verdict.reason


# ---------- G668 负例①：引文头之后、blockquote 之前另起新的话 ----------

@pytest.mark.parametrize("extra", ["不同意", "另外第二项先不做"])
def test_new_text_between_header_and_blockquote_is_not_approved(extra):
    verdict = _judge(f"<div>同意</div><div>{HEAD}</div><div>{extra}</div>{QUOTE}")
    assert not verdict.approved
    assert "不一致" in verdict.reason


def test_header_in_middle_is_kept():
    verdict = _judge(f"<div>同意</div><div>{HEAD}</div><div>另外</div><div><br></div>{QUOTE}")
    assert not verdict.approved and "不一致" in verdict.reason


def test_header_before_later_blockquote_is_kept():
    # 只认第一个顶层 blockquote 之前那一行；后面的引文头不去掉。
    html = f"<div>同意</div>{QUOTE}<div>{HEAD}</div>{QUOTE}"
    assert not _judge(html).approved


def test_header_without_blockquote_is_kept():
    html = f"<div>同意</div><div>{HEAD}</div><div>{D}</div><div>合成原文</div>"
    assert not _judge(html).approved


# ---------- 负例：只部分匹配引文头规则，不去掉 ----------

@pytest.mark.parametrize("line", [
    f"{HEAD} 第二项不做",                     # 写道: 之后还有字
    "吴九 于 2026年7月31日周五 04:09 写道",    # 缺冒号
    f"不同意 {HEAD}",                         # 前面带了否定
    f"同意。{HEAD}",                          # 前面带了「同意」：含「同意」的行一律不当引文头
])
def test_partial_header_is_kept(line):
    verdict = _judge(f"<div>同意</div><div>{line}</div>{QUOTE}")
    assert not verdict.approved


# ---------- 其余规则不变 ----------

def test_agree_plus_handover_still_manual():
    plain = f"同意，请钱七处理\n{D}\n合成原文"
    html = f"<div>同意，请钱七处理</div><div>{HEAD}</div>{QUOTE}"
    verdict = _judge(html, plain)
    assert not verdict.approved and "除「同意」外" in verdict.reason


@pytest.mark.parametrize("html", [
    f"<div>同意<img alt='但不含续费' src='cid:x'></div><div>{HEAD}</div>{QUOTE}",
    f"<style>p {{ content: '但' }}</style><div>同意</div><div>{HEAD}</div>{QUOTE}",
    f"<html><head><title>合成主题</title></head><body><div>同意</div><div>{HEAD}</div>{QUOTE}</body></html>",
])
def test_hidden_content_checks_unchanged(html):
    verdict = _judge(html)
    assert not verdict.approved and "认不准" in verdict.reason


# ---------- G668 ②：真实格式回归样本（已脱敏） ----------

SAMPLES = Path(__file__).parent / "fixtures" / "html_quote_header"


@pytest.mark.parametrize("path", sorted(SAMPLES.glob("*.json")), ids=lambda p: p.stem)
def test_real_format_samples(path):
    parts = tuple(tuple(part) for part in json.loads(path.read_text(encoding="utf-8"))["parts"])
    verdict = judge_reply(parts)
    assert verdict.approved, verdict.reason
    assert verdict.authored_parts == ("同意",)


def test_real_format_samples_present():
    assert len(list(SAMPLES.glob("*.json"))) == 2


# ---------- 0.6.3 J1（astra P1）：HTML 侧只剥客户端真实格式的引文头 ----------

J1_PLAIN_QUOTE = "> 合成原文\n> 合成原文第二行"


def _j1(line: str):
    """纯文本与 HTML 同步：第一行「同意」，第二行是 line，之后接引文。"""
    plain = f"同意\n{line}\n{J1_PLAIN_QUOTE}"
    html_line = line.replace("<", "&lt;").replace(">", "&gt;")
    html = f"<div>同意</div><div>{html_line}</div>{QUOTE}"
    return plain, html


J1_LINES = [
    "第二项暂缓，申请人写道：",                                                  # astra 原例
    "另外，申请人写道：",                                                        # 变体 1：前缀「另外」
    "另外 吴九 <wujiu@example.com> 于2026年7月31日周五 04:09写道:",
    "另外吴九 <wujiu@example.com> 于2026年7月31日周五 04:09写道:",
    "不同意 <wujiu@example.com> 于2026年7月31日周五 04:09写道:",                  # 变体 2：姓名位写「不同意」
    "不同意 <wujiu@example.com>于2026年7月2日 周四15:16写道：",
    "暂缓 <wujiu@example.com>于2026年7月2日 周四15:16写道：",
    "Not yet <wujiu@example.com>于2026年7月2日 周四15:16写道：",
    "钱七 <wujiu@example.com> wrote:",                                           # 其他格式一律不剥
    "钱七 <wujiu@example.com> 于2026-07-31 04:09写道:",
    "钱七 于2026年7月31日周五 04:09写道:",                                       # 无地址
    "在 2026年10月15日 09:30，暂缓<wujiu@example.com> 写道：",                      # 第二种格式，姓名位放审批词
    "在 2026年10月15日 09:30，第二项暂缓 吴九<wujiu@example.com> 写道：",
    "在 2026年12月1日，申请人 写道：",                                            # 缺时间与地址
]


@pytest.mark.parametrize("line", J1_LINES)
def test_j1_loose_header_in_both_parts_is_not_approved(line):
    plain, html = _j1(line)
    verdict = judge_reply((("text/plain", plain), ("text/html", html)))
    assert not verdict.approved, verdict.reason


@pytest.mark.parametrize("line", J1_LINES)
def test_j1_loose_header_plain_only_is_uncut(line):
    plain, _ = _j1(line)
    verdict = judge_reply((("text/plain", plain),))
    assert not verdict.approved and "切不准" in verdict.reason


@pytest.mark.parametrize("line", [
    "吴九 <wujiu@example.com> 于2026年7月31日周五 04:09写道:",
    "钱七 <qianqi@example.com>于2026年7月2日 周四15:16写道：",
    "在 2026年10月15日 09:30，赵六<zhaoliu@example.com> 写道：",
])
def test_j1_client_header_still_approved(line):
    plain, html = _j1(line)
    assert judge_reply((("text/plain", plain), ("text/html", html))).approved
    assert judge_reply((("text/plain", plain),)).approved


def test_j1_plain_only_divider_reply_unaffected():
    assert judge_reply((("text/plain", PLAIN),)).approved
