"""0.8.0（Trace #259 S-1-6）：080 只读演练判出的三类「会建错正式单」P0 一律不建、转人工。

用例句式取自演练里触发 P0 的真实申请，已脱敏为虚构文本：国家、公司、包名、标签、户数、号码、记录 ID 全部替换，
只保留句式。模型调用全部用替身，不连任何真实系统。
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


# ---------------------------------------------------------------- 规则本身

def test_other_packages_phrases():
    assert G.other_packages_apply(OTHER_PACKAGES)
    assert G.other_packages_apply("本次政策所有套餐均可享受")
    assert G.other_packages_apply("Customers on other bouquets also enjoy the offer")
    assert G.other_packages_apply("不限包，充值即送")
    # 否定与无关写法不触发。
    assert not G.other_packages_apply("用户充其他包不享受本政策")
    assert not G.other_packages_apply("其他包除外")
    assert not G.other_packages_apply(SINGLE)
    assert not G.other_packages_apply("不限制用户升降包")


def test_recharge_tiers():
    assert G.recharge_tiers(MULTI_TIER) == {(30, 30), (7, 7)}
    assert G.recharge_tiers(SINGLE) == {(30, 30)}
    # 同一档换写法（天 / 月）仍是一档；「看 N 个月」不算「送」。
    assert G.recharge_tiers("充30天送30天，即充一个月送一个月") == {(30, 30)}
    assert G.recharge_tiers(WATCH_TWO) == set()
    assert G.recharge_tiers("recharge 1 month get 1 month free, recharge 1 week get 1 week") == {(30, 30), (7, 7)}
    assert G.recharge_tiers("充十二个月送两个月") == {(360, 60)}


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


def test_other_items_tiers_do_not_leak(e2e):
    """另一条自己的档位不算进本条：两条各一档（不同）时都照常建。"""
    _live(e2e, [Spec("XA_month", content=SINGLE, **FUTURE),
                Spec("XA_week", content="充值一周赠送一周,允许多买多赠", **FUTURE)])
    assert sorted(_created(e2e)) == ["XA_month", "XA_week"]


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
    assert by_name["XA_plain"]["buildable"] is True
    assert e2e.flow.count("create") == 0


def test_guard_error_fails_closed(monkeypatch):
    from qianshu.approval.ports import Plan, PlanItem

    def boom(*args, **kwargs):
        raise RuntimeError("合成故障")

    monkeypatch.setattr(G, "_guard", boom)
    plan = Plan((PlanItem(key="0", name="XA", country=None, policy_type=None, benefit_type=None, values={},
                          buildable=True),))
    assert G.guard_plan(plan, None, "合成") is None
