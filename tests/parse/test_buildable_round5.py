"""#221 S-1-6 第五轮：平台前缀按全部公司并集统计；升级赠送时长引文须独立于充值时长。全部为合成文本与合成销售品。"""

from qianshu.parse.package_levels import decode_package_levels
from tests.parse.test_benefits import field, scenario
from tests.parse.test_buildable_fixes import pending
from tests.parse.test_buildable_rules import levels, run

HEADER = ("record_type,company_id,company_name,offer_id,offer_name,offer_type,is_synchronized,parent_offer_id,"
          "offer_level_type,offer_level,status,sale_start_date,sale_end_date\n")


def two_companies():
    """本公司（0001）只有 XB 平台；另一家公司（0002）有 XA 平台。"""
    rows = [
        "OFFER,0001,占位公司甲,b1,XB_Gold,基本,否,,XB,1,在售,2000-01-01,2100-01-01",
        "OFFER,0001,占位公司甲,c1,XB_Gold_copy,附属,是,b1,XB,1,在售,2000-01-01,2100-01-01",
        "OFFER,0001,占位公司甲,b2,XB_Silver,基本,否,,XB,2,在售,2000-01-01,2100-01-01",
        "OFFER,0001,占位公司甲,c2,XB_Silver_copy,附属,是,b2,XB,2,在售,2000-01-01,2100-01-01",
        "OFFER,0002,占位公司乙,b3,XA_Gold,基本,否,,XA,1,在售,2000-01-01,2100-01-01",
    ]
    return decode_package_levels((HEADER + "\n".join(rows) + "\n").encode())


# ---------- 1. 平台前缀按全部公司并集统计 ----------

def _partial_xb(offers):
    body, reply = scenario(
        "升级权益", user_scope=field("占位用户", "适用占位用户", "XA/XB Gold 升 XA/XB Silver"),
        packages=field([dict(current_package="XB Gold", gift_package="XB Silver")], "XB Gold", "XB Silver"))
    return run(body, reply, offers=offers)


def test_parallel_with_platform_unknown_to_company_is_pending():
    # astra 反例：原文写 XA/XB，本公司表里只有 XB。
    assert pending(_partial_xb(levels("XB_Gold", "XB_Silver")))


def test_other_company_prefix_counts_as_platform():
    assert pending(_partial_xb(two_companies()))


def test_single_mention_of_other_company_platform_is_pending():
    body, reply = scenario(
        "升级权益", user_scope=field("占位用户", "适用占位用户", "XA 用户另行通知"),
        packages=field([dict(current_package="XB_Gold", gift_package="XB_Silver")], "XB_Gold 升 XB_Silver"))
    assert pending(run(body, reply, offers=two_companies()))


def test_own_single_platform_still_resolves_with_other_companies_present():
    body, reply = scenario(
        "升级权益", packages=field([dict(current_package="XB_Gold", gift_package="XB_Silver")], "XB_Gold 升 XB_Silver"))
    draft = run(body, reply, offers=two_companies())
    assert [(r.current_package, r.gift_package) for r in draft.packages.value] == [("XB_Gold", "XB_Silver_copy")]


# ---------- 2. 升级赠送时长引文须独立于充值时长 ----------

def test_gift_quoting_recharge_sentence_with_hour_cap_is_pending():
    # astra 反例：「充一个月」+「升级覆盖整个充值期，但体验时长上限为48小时」，模型报 explicit_duration 30 天。
    recharge, cover = "充一个月占位甲包，升级看占位乙包", "升级覆盖整个充值期，但体验时长上限为48小时"
    body, reply = scenario(
        "升级权益", benefit_type=field("升级权益", recharge), recharge_days=field(30, recharge),
        packages=field([{"current_package": "占位甲包", "gift_package": "占位乙包"}], "① 占位甲包", recharge),
        gift_days=field({"quantity": 30, "unit": "天"}, recharge), user_scope=field("占位用户", "适用占位用户", cover))
    reply["policies"][0]["fields"]["gift_days"]["reason_code"] = "explicit_duration"
    assert run(body, reply, offers=levels()).gift_days.uncertainty is not None


def test_equal_gift_needs_separate_written_duration():
    body, reply = scenario(
        "升级权益", recharge_days=field(30, "充一个月占位甲包"),
        gift_days=field({"quantity": 30, "unit": "天"}, "升级看占位乙包"),
        user_scope=field("占位用户", "适用占位用户", "充一个月占位甲包", "升级看占位乙包"))
    assert run(body, reply, offers=levels()).gift_days.uncertainty is not None
    body, reply = scenario(
        "升级权益", recharge_days=field(30, "充一个月占位甲包"),
        gift_days=field({"quantity": 30, "unit": "天"}, "升级看占位乙包三十天"),
        user_scope=field("占位用户", "适用占位用户", "充一个月占位甲包", "升级看占位乙包三十天"))
    assert run(body, reply, offers=levels()).gift_days.value == 30


def test_separate_gift_quote_resolves():
    body, reply = scenario(
        "升级权益", recharge_days=field(30, "充一个月占位甲包"), gift_days=field(7, "送七天占位乙包"))
    assert run(body, reply, offers=levels()).gift_days.value == 7


# ---------- 第六轮：平台集合只取销售品表平台字段，普通包名首段不算平台 ----------

def ordinary_word_companies():
    """本公司只有 DTH 平台；另两家公司的包名首段是普通词（平台字段为 DTH、DTT）。"""
    rows = [
        "OFFER,0001,占位公司甲,b1,DTH_Gold,基本,否,,DTH,1,在售,2000-01-01,2100-01-01",
        "OFFER,0001,占位公司甲,c1,DTH_Gold_copy,附属,是,b1,DTH,1,在售,2000-01-01,2100-01-01",
        "OFFER,0002,占位公司乙,b2,Super_Plus,基本,否,,DTH,1,在售,2000-01-01,2100-01-01",
        "OFFER,0003,占位公司丙,b3,Nova_Max,基本,否,,DTT,1,在售,2000-01-01,2100-01-01",
    ]
    return decode_package_levels((HEADER + "\n".join(rows) + "\n").encode())


def test_ordinary_first_words_are_not_platforms():
    # 回归：第五轮按全部公司名称首段并集统计时，super、nova 被当成平台，205 条重放可建数归零。
    body, reply = scenario(
        "赠送时长", user_scope=field("占位用户", "适用占位用户", "Super 与 Nova 包用户另行通知"),
        packages=field([dict(current_package="DTH_Gold", gift_package=None)], "DTH_Gold 包用户"))
    draft = run(body, reply, offers=ordinary_word_companies())
    assert [(r.current_package, r.gift_package) for r in draft.packages.value] == [("DTH_Gold", "DTH_Gold_copy")]
