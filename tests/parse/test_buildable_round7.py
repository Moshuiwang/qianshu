"""#221 S-1-6 第七轮：按收敛线关闭（第二次）——多平台公司整项待核；升级权益赠送天数一律待核。合成数据。"""

from qianshu.parse.package_levels import decode_package_levels
from tests.parse.test_benefits import field, scenario
from tests.parse.test_buildable_fixes import pending
from tests.parse.test_buildable_rules import levels, run
from tests.parse.test_buildable_round5 import HEADER, two_companies


def table(*rows):
    lines = []
    for index, (name, platform) in enumerate(rows, 1):
        level = index if platform else ""  # 平台字段为空时级别也为空（销售品表约定）
        lines += [f"OFFER,0001,占位公司甲,b{index},{name},基本,否,,{platform},{level},在售,2000-01-01,2100-01-01",
                  f"OFFER,0001,占位公司甲,c{index},{name}_copy,附属,是,b{index},{platform},{level},在售,"
                  "2000-01-01,2100-01-01"]
    return decode_package_levels((HEADER + "\n".join(lines) + "\n").encode())


def _upgrade_rows(written, quoted, offers):
    body, reply = scenario(
        "升级权益", user_scope=field("占位用户", "适用占位用户", written),
        packages=field([dict(current_package=c, gift_package=g) for c, g in quoted],
                       *[f"{c} 升 {g}" for c, g in quoted]))
    return run(body, reply, offers=offers)


# ---------- 1. 多平台公司 ----------

def test_platforms_written_separately_only_one_quoted_is_pending():
    # astra 反例 1：原文分别写全两个平台，模型只摘 XB。本公司表只有 XB。
    written = "XA Gold 升 XA Silver；XB Gold 升 XB Silver"
    assert pending(_upgrade_rows(written, [("XB Gold", "XB Silver")], levels("XB_Gold", "XB_Silver")))
    # 另一家公司有 XA 平台时同样待核。
    assert pending(_upgrade_rows(written, [("XB Gold", "XB Silver")], two_companies()))


def test_company_with_two_platform_values_is_pending():
    # astra 反例 2：包名无下划线，表里 Gold 属 DTT、Silver 属 DTH。
    draft = _upgrade_rows("Gold 升 Silver", [("Gold", "Silver")], table(("Gold", "DTT"), ("Silver", "DTH")))
    assert pending(draft)
    assert "package_company_multi_platform" in draft.field_results["packages"].issues


def test_company_with_blank_platform_is_pending():
    draft = _upgrade_rows("Gold 升 Silver", [("Gold", "Silver")], table(("Gold", "DTH"), ("Silver", "")))
    assert pending(draft)
    assert "package_company_multi_platform" in draft.field_results["packages"].issues


def test_single_platform_company_still_resolves():
    draft = _upgrade_rows("Gold 升 Silver", [("Gold", "Silver")], table(("Gold", "DTH"), ("Silver", "DTH")))
    assert [(r.current_package, r.gift_package) for r in draft.packages.value] == [("Gold", "Silver_copy")]


# ---------- 2. 升级权益赠送天数一律待核 ----------

def test_upgrade_gift_days_always_manual():
    # astra 反例 3：赠送引文缩到含「48小时」的一句，模型报 explicit_duration 30 天。
    recharge, cap = "充一个月占位甲包，升级看占位乙包", "但体验时长上限为48小时"
    body, reply = scenario(
        "升级权益", benefit_type=field("升级权益", recharge), recharge_days=field(30, recharge),
        packages=field([{"current_package": "占位甲包", "gift_package": "占位乙包"}], "① 占位甲包", recharge),
        gift_days=field({"quantity": 30, "unit": "天"}, cap),
        user_scope=field("占位用户", "适用占位用户", "升级覆盖整个充值期，" + cap))
    reply["policies"][0]["fields"]["gift_days"]["reason_code"] = "explicit_duration"
    draft = run(body, reply, offers=levels())
    assert draft.gift_days.value is None and draft.gift_days.uncertainty is not None
    assert "upgrade_gift_days_manual" in draft.field_results["gift_days"].issues


def test_upgrade_gift_days_manual_even_with_clean_quote():
    body, reply = scenario("升级权益", recharge_days=field(30, "充一个月占位甲包"), gift_days=field(7, "送七天占位乙包"))
    assert run(body, reply, offers=levels()).gift_days.uncertainty is not None


def test_gift_duration_kind_is_unaffected():
    body, reply = scenario("赠送时长")
    assert run(body, reply, offers=levels()).gift_days.value == 30
