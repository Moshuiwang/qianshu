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
    "100\uff0d0000\uff0d1111",            # 全角横线分组
    "AB１２３４５６",              # 字母加全角数字的编号
    "ＡＢ１０００００",            # 全角字母加全角数字
])
def test_planning_leaks_now_masked(number):
    assert r.mask_numbers(f"请联系 {number} 处理") == f"请联系 {M} 处理"


# ---- 各类横线 ----

@pytest.mark.parametrize("dash", [
    "-", "\uff0d", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212", "\ufe63", "\ufe58",
])
@pytest.mark.parametrize("pad", ["", " ", "\u3000"])
def test_every_dash_kind_masked(dash, pad):
    sep = pad + dash + pad
    text = f"电话 100{sep}0000{sep}1111。"
    assert r.mask_numbers(text) == f"电话 {M}。"


# ---- 空格、点、括号分组 ----

@pytest.mark.parametrize("number", [
    "100 0000 1111",
    "100\u30000000\u30001111",         # 全角空格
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
    "开始日期 ２０２６\uff0d１２\uff0d０４",
    "开始日期 2026/12/31",
    "开始日期 2026.12.31",
    "开始日期 2026年1月5日",
    "开始日期 ２０２６年１月５日",
    "2026-12-04 - 2026-12-31",
    "2026-12-04 \u2014 2026-12-31",
    "２０２６\uff0d１２\uff0d０４ \uff0d ２０２６\uff0d１２\uff0d３１",
    "价格 15000，30 天，第 3 - 4 条，DTT_NOVA_30，X5",
])
def test_dates_and_short_numbers_kept(text):
    assert r.mask_numbers(text) == text


# ---- 替换作用在原文：遮盖片段外的全角原文一字不改 ----

def test_replacement_keeps_original_surroundings():
    text = "电话：１００ \uff0d ００００ \uff0d １１１１，日期２０２６\uff0d１２\uff0d０４，编号ＡＢ１２３４５６。"
    assert r.mask_numbers(text) == f"电话：{M}，日期２０２６\uff0d１２\uff0d０４，编号{M}。"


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
    leaks = ("100 - 0000 - 1111", "100\uff0d0000\uff0d1111", "AB１２３４５６")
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


# ---- 审核修复 1：日期保护收紧（年份 19xx/20xx、月 1\u201312、日 1\u201331；前后挨「分隔 + 数字」不保护） ----

@pytest.mark.parametrize("number", [
    "0800-00-11-22",                  # 年份不是 19xx/20xx
    "0712-34-56-78",
    "6222-00-00 0000",
    "2026-12-04-0011",                # 合法日期后紧跟「分隔 + 数字」
    "2026-12-04 0011",
    "２０２６\uff0d１２\uff0d０４\uff0d００１１",     # 全角同口径
    "0011-2026-12-04",                # 合法日期前紧挨「数字 + 分隔」
    "2026-13-04",                     # 月份越界
    "2026-12-32",                     # 日越界
    "1800-01-01",                     # 年份越界
    "２０２６\uff0d１３\uff0d０４",
])
def test_date_guard_tightened(number):
    assert r.mask_numbers(f"号码：{number}；") == f"号码：{M}；"


@pytest.mark.parametrize("text", [
    "1999-01-31",
    "2026/12/04",
    "２０２６／１２／０４",
    "2026-12-04 至 2026-12-31",
    "2026/12/04~2026/12/31",
    "2026.12.01 - 2026.12.31",
    "2026年12月4日-2026年12月31日",
])
def test_valid_dates_and_ranges_still_kept(text):
    assert r.mask_numbers(f"日期：{text}。") == f"日期：{text}。"


# ---- 审核修复 2：分隔集补充、连续空白算一个分隔单位 ----

@pytest.mark.parametrize("sep", [
    "/", "／", ",", "_", "＿", "\u00b7", "\u30fb", "、", "~", "～", "\u301c", ":", "：", "。", "\u30fc", "\u2500",
    "\u200b", "\u200d", "\ufeff",
])
def test_added_separators_masked(sep):
    assert r.mask_numbers(f"号码 100{sep}0000{sep}1111 完") == f"号码 {M} 完"


@pytest.mark.parametrize("number", [
    "100      0000      1111",          # 任意长度空白算一个单位
    "100\t\t\t\t0000\n\n\n\n1111",
    "100\u3000\u3000\u3000\u30000000 1111",
    "100   -   0000   -   1111",       # 空白 + 横线 + 空白 = 3 个单位
    "100 /\u200b0000 , 1111",          # 空白 + / + 零宽空格 = 3 个单位
])
def test_whitespace_runs_count_as_one_unit(number):
    assert r.mask_numbers(f"号码：{number}；") == f"号码：{M}；"


@pytest.mark.parametrize("text", [
    "价格 15000，30 天",                # 全角逗号是分句标点，不作数字分组
    "第 1/2 条，共 3 条",                # 不足 7 位数字
    "R7、R8 不放行",
    "时长 30 天 / 90 天",
])
def test_short_numbers_with_new_separators_kept(text):
    assert r.mask_numbers(text) == text
