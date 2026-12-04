"""#221 S-1-4 第 6 项：create_order 按 S-1-6 交付清单放宽派生核对（合成数据）。"""

import pytest

from qianshu.mingdao import create_order as O
from qianshu.parse.benefits import BenefitCatalog

REASON = "草稿字段缺少可核证据"


def _draft(*, tags=("XA_gold_image",), benefit="赠送时长", hints=()):
    results = {key: {"evidence": []} for key in ("user_tags", "benefit_type", "company", "start_date")}
    return {"field_results": results, "user_tags": {"value": list(tags)}, "scope": {"has_title": False},
            "benefit_type": {"value": benefit}, "hints": list(hints)}


def _result(name, original):
    inputs = {"policy_name": ["user_tags"], "packages": ["benefit_type", "company", "start_date", "packages"],
              "after_offer_package": ["after_offer_package"]}[name]
    return {"input_fields": inputs, "evidence": [], "statement": {"value": original}}


def check(name, value, original, draft=None, **kw):
    O.check_derivation(name, value, _result(name, original), draft or _draft(), [], REASON, **kw)


# ---- policy_name ----

@pytest.mark.parametrize("value", ["XA_gold_image", "XA_gold"])
def test_policy_name_accepts_tag_or_tag_without_image(value):
    check("policy_name", value, None)


def test_policy_name_from_title_like_original_takes_stripped_tag():
    check("policy_name", "XA_gold", "十二月 合成活动")


@pytest.mark.parametrize("value, original", [("XB_gold", None), ("XA_gold", "XB_gold"), ("XA_gold_imag", None)])
def test_policy_name_mismatch_still_blocks(value, original):
    with pytest.raises(O.Stop):
        check("policy_name", value, original)


def test_policy_name_requires_unique_tag():
    with pytest.raises(O.Stop):
        check("policy_name", "XA_gold", None, _draft(tags=("XA_gold", "XB_gold")))


# ---- packages ----

def _row(current, gift):
    return {"current_package": current, "gift_package": gift}


def test_packages_normalized_names_pass():
    check("packages", [_row("XA_Gold", "XA_Gold_copy")], [_row("xa gold", None)])


def test_packages_stripped_platform_prefix_pass():
    check("packages", [_row("XA_Gold", "XA_Gold_copy")], [_row("Gold", "Gold")])


def test_packages_parallel_rows_may_be_fewer_than_derived():
    check("packages", [_row("XA Gold", "XA Gold_copy"), _row("XB Gold", "XB Gold_copy")], [_row("XA/XB Gold", None)])


def test_packages_alias_needs_parse_hint():
    hint = "简称 g1 按别名表取 XA_Gold"
    check("packages", [_row("XA_Gold", "XA_Gold_copy")], [_row("g1", None)], _draft(hints=(hint,)))
    with pytest.raises(O.Stop):
        check("packages", [_row("XA_Gold", "XA_Gold_copy")], [_row("g1", None)])


def test_packages_upgrade_gift_compared_by_normalized_name():
    check("packages", [_row("XA_Gold", "XA_Plus_copy")], [_row("XA Gold", "xa plus")],
          _draft(benefit="升级权益"))


@pytest.mark.parametrize("value, original, benefit", [
    ([_row("XA_Silver", "XA_Silver_copy")], [_row("XA Gold", None)], "赠送时长"),     # 当前包查表结果不同
    ([_row("XA_Gold", "XA_Plus_copy")], [_row("XA Gold", None)], "赠送时长"),        # 赠送时长受赠包不是本包
    ([_row("XA_Gold", "XA_Plus_copy")], [_row("XA Gold", "XA Max")], "升级权益"),     # 受赠包查表结果不同
    ([_row("XA_Gold", "XA_Plus")], [_row("XA Gold", "XA Plus")], "升级权益"),         # 受赠包不是 _copy
    ([_row("XA_Gold", "XA_Gold_copy")], [_row("XA Gold", None), _row("XB Gold", None)], "赠送时长"),  # 派生行不够
    ([_row("XA_Gold", "XA_Gold_copy"), _row("XB_Gold", "XB_Gold_copy")], [_row("XA Gold", None)], "赠送时长"),  # 多出行
])
def test_packages_lookup_mismatch_blocks(value, original, benefit):
    with pytest.raises(O.Stop):
        check("packages", value, original, _draft(benefit=benefit))


# ---- after_offer_package ----

CATALOG = BenefitCatalog(package_names=("XA_Gold", "XA_Silver"))


def test_after_offer_package_catalog_normalized_passes():
    check("after_offer_package", "XA_Gold", "xa-gold", catalog=CATALOG)


@pytest.mark.parametrize("value, original", [("XA_Silver", "xa-gold"), ("XA_Gold", "XA_Bronze")])
def test_after_offer_package_catalog_mismatch_blocks(value, original):
    with pytest.raises(O.Stop):
        check("after_offer_package", value, original, catalog=CATALOG)


# ---- adjustments ----

def test_parse_hints_merge_into_adjustments_and_others_do_not():
    hints = ["政策名取自标签", "罚停天数原文未写，按留空处理", "节目包按申请所列 2 行，提交前请核对是否需补行",
             "包名 XA/XB Gold 按并列平台展开为 XA Gold、XB Gold", "公司对照表缺失或无效", "任意提醒"]
    assert O.parse_adjustments(hints) == hints[:4]
