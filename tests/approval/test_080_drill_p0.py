"""0.8.0（Trace #259 S-1-6）：080 只读演练判出的三类「会建错正式单」P0 一律不建、转人工。

用例句式取自演练里触发 P0 的真实申请，已脱敏为虚构文本：国家、公司、包名、标签、户数、号码、记录 ID 全部替换，
只保留句式。模型调用全部用替身，不连任何真实系统。

0.9.0（#270 S-1-1）起两类写法只作触发：这里的用例都没有模型的适用范围 / 充值档说明（没有展开端口），
因此仍不建；有说明时的放行与硬校验见 test_090_expand.py。
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from approval_fakes import T0
from e2e_fakes import E2E, Spec

from qianshu.approval import guard as G
from qianshu.approval.adapters import block_category
from qianshu.approval.ports import NEEDS_REVIEW, Filled, reason_category
from qianshu.feishu import report as R

FUTURE = dict(start="2026-12-20", end="2027-01-20")

# P0-1 句式：申请写明「用户充其他包亦享受」，草稿只列本条 1 个包。
OTHER_PACKAGES = ("充一个月赠送一个月,允许多买多赠,不限制用户升降包,用户充其他包亦享受充一送一政策.3个坐席。"
                  "使用场景：外呼接通且愿意参加的用户享受优惠")
# Q-1 句式：月档与周档并存（演练里同句还带「其他包亦享受」；这里另去掉它，单独证明多档规则）。
MULTI_TIER = "充一个月赠送一个月,充值一周赠送一周,允许多买多赠,不限制用户升降包。2个坐席"
MULTI_TIER_REAL = ("充一个月赠送一个月,充值一周赠送一周,允许多买多赠,不限制用户升降包,"
                   "用户充其他包亦享受充一送一政策.5个坐席")
# Q-2 句式：原文不写「送」，写「充一个月某包 金额，看2个月某包」，赠送天数交模型补全。
WATCH_TWO = "充一个月甲包 1000，看2个月甲包。外呼接通且缴费享受优惠"
# 正常：单档单包。
SINGLE = "充一个月赠送一个月,允许多买多赠,不限制用户升降包。2个坐席"


class QueueFiller:
    """FillPort 替身：按请求先后依次给赠送天数（模拟演练里同封 4 条补出 30 / 30 / 60 / 30）。"""

    def __init__(self, values):
        self.values = list(values)
        self.requests = []

    def fill(self, request):
        self.requests.append(request)
        value = self.values.pop(0)
        return Filled({"gift_days": (value, "合成依据")})


@pytest.fixture
def e2e(tmp_path):
    world = E2E(tmp_path)
    world.pipeline.real_validate = True
    yield world
    world.ledger.close()


def _live(e2e, specs, preamble=""):
    e2e.application("<a1@example.org>", list(specs), preamble=preamble)
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", text="同意")
    return e2e.run()


def _created(e2e) -> list[str]:
    return [call[1] for call in e2e.flow.calls if call[0] == "create"]


# ---------------------------------------------------------------- 规则本身（整封口径，PR #266 修复轮）

# 两家审核给出的漏写法（合成句子）：全部须判不建。值为应命中的规则：scope = 多包，tier = 多档。
MISSED = {
    # 多包：反向语序、局部例外（不做例外判断）、繁体全角、换行、尾注、英文。
    "本优惠也适用于其他套餐": "scope",
    "用户充其他包亦享受，但甲包除外": "scope",
    "用户充其他包不享受本政策": "scope",
    "充值任意包即送7天": "scope",
    "任意包充值一个月赠送一个月": "scope",
    "所有节目包用户均可参加": "scope",
    "本次活动所有套餐通用": "scope",
    "其余包同样适用": "scope",
    "各包用户均可": "scope",
    "不限包，充值即送": "scope",
    "用戶充其他節目包亦享受": "scope",
    "ＤＴＴ所有節目包均可": "scope",
    "用户充其\n他包亦享受": "scope",
    "1.甲包用户 充一个月赠送一个月\n2.乙包用户 充一个月赠送一个月\n备注：以上政策全部产品适用": "scope",
    "Customers on other bouquets also enjoy the offer": "scope",
    "Valid for any package": "scope",
    "applies to all plans": "scope",
    "every package is eligible": "scope",
    # 多档：周档月档并存、省略第二个「充」、不带单位、按包分档、繁体、英文、「充 X 看 Y」双档、跨条目单档不同。
    "充一个月赠送一个月,充值一周赠送一周,允许多买多赠": "tier",
    "充30天送3天或7天送1天": "tier",
    "充1送1，充3送2": "tier",
    "月包送7天，周包送1天": "tier",
    "充一個月贈送一個月，充值一週贈送一週": "tier",
    "充１个月送１个月，充１周送１周": "tier",
    "recharge 1 month get 1 month free, recharge 1 week get 1 week free": "tier",
    "充1个月看2个月，充2个月看4个月": "tier",
    "充1个月或3个月，均可参加": "tier",
    "1.甲包用户 充一个月送一个月\n2.乙包用户 充一个月送两个月": "tier",
    "充值一个月赠送\n一个月；充值一周赠送一周": "tier",
    # 收口轮（编排者给出）：范围词「全包 / 别的」、包词「bouquet」、8 字间隔；跨句不同充值档、续费 / 奖励、不带单位档。
    "甲包充一个月送7天，本次活动全包适用。": "scope",
    "甲包充一个月送7天，别的包也可以参加。": "scope",
    "甲包充值30天送3天，其他在售基础套餐也适用。": "scope",
    "其他bouquet也享受": "scope",
    "任一档位均可参加": "scope",
    "每个包都可以": "scope",
    "甲包充值30天送3天；充值90天送3天。": "tier",
    "充1个月送7天。充3个月送7天": "tier",
    "续费1个月奖励7天，续费3个月奖励30天": "tier",
    "充1送1；充一周送一周": "tier",
    "缴费一个月延长一个月，缴费一周加送一周": "tier",
}


@pytest.mark.parametrize("text, rule", MISSED.items())
def test_missed_phrasings_hit(text, rule):
    if rule == "scope":
        assert G.other_packages_apply(text)
    else:
        assert G.multi_tier(text)


@pytest.mark.parametrize("text", [
    SINGLE,
    WATCH_TWO,
    "充一个月送一个月，即充一送一",
    "活动期 2026年11月16日——2026年11月30日，充一个月送一个月",
    "不限制用户升降包，充值 30 天送 3 天",
])
def test_plain_single_package_single_tier_not_hit(text):
    assert not G.other_packages_apply(text) and not G.multi_tier(text)


def test_reason_texts_are_categorised():
    for reason in G.blocked_reasons().values():
        assert reason_category(reason) == NEEDS_REVIEW
        assert block_category(reason) == "需人工确认取值" and "需人工确认取值" in R.BLOCK_REASONS


# ---------------------------------------------------------------- P0-1 多包适用

def test_other_packages_item_not_built(e2e):
    _live(e2e, [Spec("XA_other_pkg", content=OTHER_PACKAGES, **FUTURE)])
    assert _created(e2e) == []
    assert e2e.messages(G.OTHER_PACKAGES)


def test_other_packages_in_shared_preamble_blocks_items(e2e):
    """演练里「其他包亦享受」也写在批次前言：前言不属于任何一条，对每条都算。"""
    _live(e2e, [Spec("XA_a", content=SINGLE, **FUTURE), Spec("XA_b", content=SINGLE, **FUTURE)],
          preamble="本次政策采用充一个月赠送一个月,用户充其他包亦享受充一送一政策.")
    assert _created(e2e) == []
    [message] = e2e.messages(G.OTHER_PACKAGES)
    assert message.count(G.OTHER_PACKAGES) == 2


# ---------------------------------------------------------------- Q-1 多档充值

def test_multi_tier_item_not_built(e2e):
    _live(e2e, [Spec("XA_tier", content=MULTI_TIER, **FUTURE)])
    assert _created(e2e) == []
    assert e2e.messages(G.MULTI_TIER)


def test_multi_tier_with_other_packages_not_built(e2e):
    _live(e2e, [Spec("XA_tier_real", content=MULTI_TIER_REAL, **FUTURE)])
    assert _created(e2e) == []


def test_two_items_with_different_single_tiers_both_blocked(e2e):
    """触发多个时长而没有模型的充值档说明：两条都不建（有说明时各自单档照常建，见 test_090_expand.py）。"""
    _live(e2e, [Spec("XA_month", content=SINGLE, **FUTURE),
                Spec("XA_week", content="充值一周赠送一周,允许多买多赠", **FUTURE)])
    assert _created(e2e) == []
    [message] = e2e.messages(G.MULTI_TIER)
    assert message.count(G.MULTI_TIER) == 2


def test_footnote_scope_blocks_every_item(e2e):
    """尾注里的范围用语对整封所有条目生效（以前会被划进末条主段、只拦末条）。"""
    e2e.application("<a1@example.org>", [Spec("XA_a", content=SINGLE, **FUTURE),
                                         Spec("XA_b", content=SINGLE, **FUTURE)])
    key = next(iter(e2e.pipeline.specs))
    specs = e2e.pipeline.specs.pop(key)
    text = key + "备注：以上政策所有套餐通用\n"
    e2e.pipeline.specs[text] = specs
    e2e.mail.application("<a2@example.org>", text, when=T0)
    e2e.mail.reply("<r1@example.com>", "<a2@example.org>", text="同意")
    e2e.run()
    assert _created(e2e) == []
    [message] = e2e.messages(G.OTHER_PACKAGES)
    assert message.count(G.OTHER_PACKAGES) == 2


# ---------------------------------------------------------------- Q-2 补全天数不一致

def test_fill_mismatch_items_not_built(e2e):
    e2e.filler = QueueFiller([30, 30, 60, 30])
    specs = [Spec(f"XA_watch_{n}", content=WATCH_TWO, uncertain=("gift_days",), **FUTURE) for n in "abcd"]
    _live(e2e, specs)
    assert len(e2e.filler.requests) == 4
    assert _created(e2e) == []
    [message] = e2e.messages("补全的赠送天数与同一申请同类条目不一致")
    assert message.count("补全的赠送天数与同一申请同类条目不一致") == 4


def test_fill_consistent_items_still_built(e2e):
    e2e.filler = QueueFiller([30, 30])
    specs = [Spec(f"XA_watch_{n}", content=WATCH_TWO, uncertain=("gift_days",), **FUTURE) for n in "ab"]
    _live(e2e, specs)
    assert sorted(_created(e2e)) == ["XA_watch_a", "XA_watch_b"]


# ---------------------------------------------------------------- 正常条目不受影响

def test_single_tier_single_package_still_built(e2e):
    _live(e2e, [Spec("XA_plain", content=SINGLE, **FUTURE)])
    assert _created(e2e) == ["XA_plain"]


def test_drill_counts_guarded_items_as_not_built(e2e):
    e2e.mode, e2e.live_since = "dryrun", None
    e2e.application("<a1@example.org>", [Spec("XA_other_pkg", content=OTHER_PACKAGES, **FUTURE),
                                         Spec("XA_plain", content=SINGLE, **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    e2e.run()
    [record] = [json.loads(p.read_text()) for p in (e2e.tmp / "drill").glob("*.json") if p.name != "summary.json"]
    by_name = {item["name"]: item for item in record["items"]}
    assert by_name["XA_other_pkg"]["buildable"] is False
    assert by_name["XA_other_pkg"]["buildable_test"] is False
    assert by_name["XA_other_pkg"]["reason"] == G.OTHER_PACKAGES
    # 触发了范围用语而没有模型说明：同封的单档单包条目一并不建。
    assert by_name["XA_plain"]["buildable"] is False and by_name["XA_plain"]["reason"] == G.OTHER_PACKAGES
    assert e2e.flow.count("create") == 0


def test_guard_error_fails_closed(monkeypatch):
    from qianshu.approval.ports import Plan, PlanItem

    def boom(*args, **kwargs):
        raise RuntimeError("合成故障")

    monkeypatch.setattr(G, "_guard", boom)
    plan = Plan((PlanItem(key="0", name="XA", country=None, policy_type=None, benefit_type=None, values={},
                          buildable=True),))
    assert G.guard_plan(plan, None, "合成") is None


def test_legacy_rules_are_unioned(monkeypatch):
    """收口轮：首轮逐句规则（guard_legacy）任一命中即拦，新口径不得回退。"""
    from qianshu.approval import guard_legacy as L

    plain = "充值 30 天送 3 天"
    assert not G.other_packages_apply(plain) and not G.multi_tier(plain)
    monkeypatch.setattr(L, "other_packages_apply", lambda text: True)
    monkeypatch.setattr(L, "recharge_tiers", lambda text: {(30, 30), (7, 7)})
    assert G.other_packages_apply(plain) and G.multi_tier(plain)
