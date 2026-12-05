"""0.7.1（Trace #259，S-1-1）号码遮盖补漏：NFKC 归一判定、数字间分隔放宽到 3 个字符（空格、各类横线、点、括号）。
号码均为明显虚构的合成值（大段 0 与 1）。"""

import pytest

from qianshu.config import Config
from qianshu.feishu import report as r

M = r.NUMBER_MASK
_OWNER = ("ou_synthetic", "配置负责人")


# ---- 规划期实测的 3 种漏遮写法 ----

@pytest.mark.parametrize("number", [
    "100 - 0000 - 1111",          # 空格-横线-空格分组
    "100－0000－1111",            # 全角横线分组
    "AB１２３４５６",              # 字母加全角数字的编号
    "ＡＢ１０００００",            # 全角字母加全角数字
])
def test_planning_leaks_now_masked(number):
    assert r.mask_numbers(f"请联系 {number} 处理") == f"请联系 {M} 处理"


# ---- 各类横线 ----

@pytest.mark.parametrize("dash", [
    "-", "－", "‐", "‑", "‒", "–", "—", "―", "−", "﹣", "﹘",
])
@pytest.mark.parametrize("pad", ["", " ", "　"])
def test_every_dash_kind_masked(dash, pad):
    sep = pad + dash + pad
    text = f"电话 100{sep}0000{sep}1111。"
    assert r.mask_numbers(text) == f"电话 {M}。"


# ---- 空格、点、括号分组 ----

@pytest.mark.parametrize("number", [
    "100 0000 1111",
    "100　0000　1111",         # 全角空格
    "+00 100 0000 1111",
    "＋００ １００ ００００ １１１１",   # 全角加号、数字、空格
    "1000 0000 0000 1111",           # 16 位卡号空格分组
    "(000) 000 1111",
    "（０００）０００ １１１１",          # 全角括号
    "100.0000.1111",
    "100 . 0000 . 1111",
    "１００．００００．１１１１",
    "100)-(0000 1111",               # 三个分隔字符的组合
])
def test_space_dot_paren_groups_masked(number):
    assert r.mask_numbers(f"号码：{number}；") == f"号码：{M}；"


def test_more_than_three_separators_do_not_join():
    # 4 个分隔字符不再连成一段；两边各自不足 7 位数字，不遮
    text = "第 1000 -- - 100 段"
    assert r.mask_numbers(text) == text


# ---- 日期不误遮、短数字保留 ----

@pytest.mark.parametrize("text", [
    "开始日期 2026-12-04",
    "开始日期 ２０２６－１２－０４",
    "开始日期 2026/12/31",
    "开始日期 2026.12.31",
    "开始日期 2026年1月5日",
    "开始日期 ２０２６年１月５日",
    "2026-12-04 - 2026-12-31",
    "2026-12-04 — 2026-12-31",
    "２０２６－１２－０４ － ２０２６－１２－３１",
    "价格 15000，30 天，第 3 - 4 条，DTT_NOVA_30，X5",
])
def test_dates_and_short_numbers_kept(text):
    assert r.mask_numbers(text) == text


# ---- 替换作用在原文：遮盖片段外的全角原文一字不改 ----

def test_replacement_keeps_original_surroundings():
    text = "电话：１００ － ００００ － １１１１，日期２０２６－１２－０４，编号ＡＢ１２３４５６。"
    assert r.mask_numbers(text) == f"电话：{M}，日期２０２６－１２－０４，编号{M}。"


def test_char_expanding_to_several_chars_masked_once():
    # 「⑴」归一为「(1)」，片段边界落在同一原文字符上时只出一个遮盖标记
    assert r.mask_numbers("编号 ⑴0000111 完") == f"编号 {M} 完"


# ---- 群汇报出口：回复、需补充字段、自动调整、不建原因 ----

class _Sent(list):
    def __call__(self, text):
        self.append(text)


def test_group_report_outlets_use_new_mask():
    sent = _Sent()
    rep = r.Reporter(sent, _OWNER, Config({"MINGDAO_PASSWORD": "合成凭据值-ZYXWVUTSRQ"}))
    leaks = ("100 - 0000 - 1111", "100－0000－1111", "AB１２３４５６")
    rep.report(r.Unbuilt(
        (r.UnbuiltItem("示例政策", f"合成原因：申请写 {leaks[0]}"),),
        approved=True, reply=f"同意，电话 {leaks[1]}", fields=(("客户号", leaks[2]),),
        adjustments=(f"联系人：合成（依据：申请原文写 {leaks[0]}）",)))
    [text] = sent
    for leak in leaks:
        assert leak not in text
    assert text.count(M) == 4
    for digits in ("0000", "1111", "１２３４５６"):
        assert digits not in text
