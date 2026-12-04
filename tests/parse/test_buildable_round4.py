"""#221 S-1-6 第四轮：按收敛线关闭并列平台展开与升级覆盖取充值天数。全部为合成文本与合成销售品。"""

from tests.parse.test_benefits import field, scenario
from tests.parse.test_buildable_fixes import pending
from tests.parse.test_buildable_rules import levels, package_case, run

OFFERS = ("XA_Gold", "XB_Gold", "XA_Silver", "XB_Silver", "XA_Bronze")


# ---------- 并列平台展开关闭：本条原文出现两个及以上本公司平台即整项待核 ----------

def test_two_lines_with_partial_quote_is_pending():
    line1, line2 = "XA/XB Gold 升 XA/XB Silver", "XA Bronze 升 XA Gold"
    body, reply = scenario(
        "升级权益", user_scope=field("占位用户", "适用占位用户", line1, line2),
        packages=field([dict(current_package="XB Gold", gift_package="XB Silver"),
                        dict(current_package="XA Bronze", gift_package="XA Gold")], "XB Gold", "XB Silver", line2))
    assert pending(run(body, reply, offers=levels(*OFFERS)))


def test_and_joined_platforms_are_pending():
    body, reply = package_case("赠送时长", [("XB Gold", None)], ["XA and XB Gold 包用户"])
    assert pending(run(body, reply, offers=levels(*OFFERS)))


def test_fully_written_parallel_rows_are_pending_too():
    body, reply = package_case("升级权益", [("XA/XB Gold", "XA/XB Silver")], ["XA/XB Gold 升 XA/XB Silver"])
    assert pending(run(body, reply, offers=levels(*OFFERS)))


def test_single_platform_policy_still_resolves():
    body, reply = package_case("升级权益", [("XA_Bronze", "XA_Gold")], ["XA_Bronze 升 XA_Gold"])
    # 第七轮起多平台公司整项待核，正例改用单一平台公司。
    draft = run(body, reply, offers=levels("XA_Bronze", "XA_Gold"))
    assert [(r.current_package, r.gift_package) for r in draft.packages.value] == [("XA_Bronze", "XA_Gold_copy")]


# ---------- 升级覆盖取充值天数关闭 ----------

TERMS = "充一个月占位甲包，升级看占位乙包"


def _upgrade(sentence, cover_quote):
    body, reply = scenario(
        "升级权益", benefit_type=field("升级权益", TERMS), recharge_days=field(30, TERMS),
        packages=field([{"current_package": "占位甲包", "gift_package": "占位乙包"}], "① 占位甲包", TERMS),
        gift_days=field({"quantity": 30, "unit": "天"}, TERMS, cover_quote),
        user_scope=field("占位用户", "适用占位用户", sentence))
    reply["policies"][0]["fields"]["gift_days"]["reason_code"] = "upgrade_covers_recharge"
    return run(body, reply, offers=levels())


def test_negation_outside_quote_is_pending():
    assert _upgrade("升级不覆盖整个充值期", "覆盖整个充值期").gift_days.uncertainty is not None


def test_hour_cap_is_pending():
    sentence = "升级覆盖整个充值期，但体验时长上限为48小时"
    assert _upgrade(sentence, sentence).gift_days.uncertainty is not None


def test_plain_cover_wording_no_longer_releases():
    draft = _upgrade("升级覆盖整个充值期", "升级覆盖整个充值期")
    assert draft.gift_days.value is None and draft.gift_days.uncertainty is not None
