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
    f"<p>同意</p><p>钱七 &lt;qianqi@example.com&gt; wrote:</p>{QUOTE}",                 # 英文引文头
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
