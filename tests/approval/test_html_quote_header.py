"""0.6.3 判同意（Trace #221）。

G668 原为「HTML 段去掉 blockquote 前紧贴的引文头行后与纯文本比对」；J1 第三轮按 G673（产品负责人：放宽、尽快跑通）
改为产品文档 6.1 的原始关键词规则：有纯文本段时只按纯文本切分与判定，HTML 段不再比对；没有纯文本段时才用 HTML
段切新写部分，并只在此时做隐藏内容检查。
"""

import json
from pathlib import Path

import pytest

from qianshu.approval.judge import judge_reply

D = "---- 回复的原邮件 ----"
PLAIN = f"同意\n{D}\n合成原文"
HEAD = "吴九 &lt;wujiu@example.com&gt; 于 2026年7月31日周五 04:09 写道:"
QUOTE = "<blockquote>合成原文</blockquote>"


def _both(plain: str, html: str):
    return judge_reply((("text/plain", plain), ("text/html", html)))


# ---------- 原线上问题：HTML 引文头不再导致「不一致」 ----------

@pytest.mark.parametrize("html", [
    f"<div>同意</div><div>{HEAD}</div>{QUOTE}",
    f"<div>同意</div><div><br></div><div>{HEAD}<br></div><div><br></div>{QUOTE}",
])
def test_html_quote_header_no_longer_blocks(html):
    verdict = _both(PLAIN, html)
    assert verdict.approved, verdict.reason


# ---------- 新口径：含「同意」且无否定词即同意 ----------

def test_agree_plus_handover_is_approved():
    # G673：「同意，请某某协助」这类也算同意（原 G628 交人工）。
    plain = f"同意，请钱七协助\n{D}\n合成原文"
    verdict = _both(plain, f"<div>同意，请钱七协助</div>{QUOTE}")
    assert verdict.approved and verdict.authored == "同意，请钱七协助"


@pytest.mark.parametrize("text", ["不同意", "未同意", "没同意", "暂不同意", "不能同意", "无法同意", "同意吗", "是否同意",
                                  "同不同意"])
def test_negatives_still_block(text):
    assert not judge_reply((("text/plain", f"{text}\n{D}\n合成原文"),)).approved


def test_plain_cut_uncertain_still_blocks():
    assert not judge_reply((("text/plain", "同意\n没有任何分隔的原文"),)).approved


# ---------- astra 构造例：按新口径判同意（G673 裁定属 P2，记账） ----------

@pytest.mark.parametrize("line", [
    "第二项暂缓，申请人写道：",
    "仅首项 <a@example.org>于2026年7月2日 周四15:16写道：",
])
def test_astra_constructed_header_is_approved_p2(line):
    # 纯文本切分把「…写道：」整行当作引文头切掉，新写部分只剩「同意」。G673：放宽口径下接受，记为 P2。
    plain = f"同意\n{line}\n> 合成原文"
    html_line = line.replace("<", "&lt;").replace(">", "&gt;")
    assert _both(plain, f"<div>同意</div><div>{html_line}</div>{QUOTE}").approved
    assert judge_reply((("text/plain", plain),)).approved


# ---------- 隐藏内容检查只在仅有 HTML 时生效 ----------

@pytest.mark.parametrize("html", [
    f"<div>同意<img alt='但不含续费' src='cid:x'></div>{QUOTE}",
    f"<style>p {{ content: '但' }}</style><div>同意</div>{QUOTE}",
    f"<html><head><title>合成主题</title></head><body><div>同意</div>{QUOTE}</body></html>",
])
def test_hidden_content_only_checked_for_html_only(html):
    verdict = judge_reply((("text/html", html),))
    assert not verdict.approved and "切不准" in verdict.reason
    assert _both(PLAIN, html).approved


def test_html_only_reply_cut_by_html():
    verdict = judge_reply((("text/html", f"<div>同意</div><div>{HEAD}</div>{QUOTE}"),))
    assert verdict.approved, verdict.reason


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
