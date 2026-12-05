"""0.9.0（Trace #270 S-1-1）：节目包适用范围、多包展开与多档保留；原文复核收窄为对模型说明的矛盾校验。

全部为虚构写法：包名、平台、标签、公司均为合成占位，只保留句式；模型调用一律用替身，不连任何真实系统。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import timedelta
from types import SimpleNamespace

import e2e_fakes
import pytest
from approval_fakes import T0
from e2e_fakes import E2E, FakeFlow, Spec

from qianshu.approval import fill as FL
from qianshu.approval import guard as G
from qianshu.approval.adapters import MingdaoAdapter, block_category
from qianshu.approval.ports import NEEDS_REVIEW, Parsed, Plan, PlanItem, reason_category
from qianshu.mingdao import flow as F

FUTURE = dict(start="2026-12-20", end="2027-01-20")


# ---------------------------------------------------------------- 合成工具

def _row(name, gift="copy"):
    return {"current_package": name, "gift_package": f"{name}_copy" if gift == "copy" else gift}


def _parsed(*package_lists, filled=()):
    """Parsed 替身：每条草稿的节目包行（已查实）；filled 里的序号记为模型补全的节目包。"""
    export = {"drafts": [{"field_results": {"packages": {"source": "模型补全" if i in filled else "查表派生"}}}
                         for i in range(len(package_lists))]}
    drafts = tuple(SimpleNamespace(
        policy=SimpleNamespace(draft=SimpleNamespace(packages=SimpleNamespace(
            value=[SimpleNamespace(**_row(name)) for name in names]))), export=export)
        for names in package_lists)
    return Parsed(drafts)


def _item(index, packages, recharge=30, gift=30, *, benefit="赠送时长", multiplier=1, repeat="是", name=None):
    values = {"packages": [_row(p) for p in packages], "recharge_days": recharge, "gift_days": gift,
              "repeat_bonus": repeat, "effective_multiplier": multiplier}
    return PlanItem(key=str(index), name=name or f"XA_tag_{index}", country="甲国", policy_type="定向政策",
                    benefit_type=benefit, values=values, buildable=True, buildable_test=True, draft_index=index,
                    company="合成公司", adjustments=("节目包按申请所列 1 行，提交前请核对是否需补行",))


def _tier(r, g, quote):
    return {"recharge_days": r, "gift_days": g, "quote": quote}


def _scope(value, quote=""):
    return {"value": value, "quote": quote}


def _complete(reply):
    """模型回复替身补上 missing_packages=[]（缺这一项本身按异常转人工，见 test_missing_packages_not_a_list_goes_to_manual）。"""
    if not isinstance(reply, dict) or not isinstance(reply.get("policies"), dict):
        return reply
    policies = {key: ({"missing_packages": [], **entry} if isinstance(entry, dict) else entry)
                for key, entry in reply["policies"].items()}
    return {**reply, "policies": policies}


def _guarded(text, items, reply, parsed, history=None, *, raw=False):
    plan = Plan(tuple(items))
    reply = reply if raw else _complete(reply)
    expansion = G.evaluate(reply, plan, parsed, text, history or {}) if reply is not None else None
    return G.guard_plan(plan, parsed, text, expansion), expansion


# ---------------------------------------------------------------- 4 类误拦（虚构写法）：触发但有模型说明即放行

MISBLOCK_TIERS = "政策一：甲包用户充一个月送一个月。\n政策二：乙包用户充一周送一周。"
MISBLOCK_LISTED = "续费任意包（XA_Alpha、XA_Beta 均可）充一个月送一个月。"
MISBLOCK_USERS = "所有节目包用户均罚停三至六个月，本次 XA_Alpha 用户充一个月送一个月。"
MISBLOCK_RANGE = "近期未续费0-180天的用户，充值一个月赠送一个月。"


def test_misblock_texts_still_trigger_the_old_rules():
    """四类写法仍会触发（触发只决定要不要模型说明），说明是校验而不是触发在放行。"""
    assert G.multi_tier(MISBLOCK_TIERS)
    assert G.other_packages_apply(MISBLOCK_LISTED)
    assert G.other_packages_apply(MISBLOCK_USERS)
    assert G.multi_tier(MISBLOCK_RANGE)


def test_misblock_separate_single_tier_policies_built():
    items = [_item(0, ["XA_Alpha"], 30, 30), _item(1, ["XA_Beta"], 7, 7)]
    reply = {"policies": {"0": {"package_scope": _scope("none"), "tiers": [_tier(30, 30, "充一个月送一个月")]},
                          "1": {"package_scope": _scope("none"), "tiers": [_tier(7, 7, "充一周送一周")]}}}
    plan, _ = _guarded(MISBLOCK_TIERS, items, reply, _parsed(["XA_Alpha"], ["XA_Beta"]))
    assert [i.buildable for i in plan.items] == [True, True]
    assert plan.items[1].values["recharge_days"] == 7


def test_misblock_listed_after_any_package_built_without_expansion():
    """「任意包」后已列包、本条行都在：照建不展开（修复轮 F3 起列出的包须都在本条行里）。"""
    items = [_item(0, ["XA_Alpha", "XA_Beta"])]
    entry = {"package_scope": _scope("G", "续费任意包（XA_Alpha、XA_Beta 均可）"),
             "packages": [{"current_package": "XA_Gamma"}], "tiers": [_tier(30, 30, "充一个月送一个月")]}
    plan, expansion = _guarded(MISBLOCK_LISTED, items, {"policies": {"0": entry}}, _parsed(["XA_Alpha", "XA_Beta"]))
    assert all(i.buildable for i in plan.items)
    assert not expansion.items[0].changes
    assert plan.items[0].values["packages"] == [_row("XA_Alpha"), _row("XA_Beta")]


def test_misblock_scope_word_about_users_built():
    reply = {"policies": {"0": {"package_scope": _scope("O", "所有节目包用户均罚停三至六个月"),
                                "tiers": [_tier(30, 30, "充一个月送一个月")]}}}
    plan, _ = _guarded(MISBLOCK_USERS, [_item(0, ["XA_Alpha"])], reply, _parsed(["XA_Alpha"]))
    assert plan.items[0].buildable


def test_misblock_day_range_is_not_a_tier():
    reply = {"policies": {"0": {"package_scope": _scope("none"), "tiers": [_tier(30, 30, "充值一个月赠送一个月")]}}}
    plan, _ = _guarded(MISBLOCK_RANGE, [_item(0, ["XA_Alpha"])], reply, _parsed(["XA_Alpha"]))
    assert plan.items[0].buildable


@pytest.mark.parametrize("text", [MISBLOCK_TIERS, MISBLOCK_LISTED, MISBLOCK_USERS, MISBLOCK_RANGE])
def test_trigger_without_model_statement_blocks(text):
    """矛盾校验：原文触发而模型没有说明（含调用失败、没有补全端口）即不建。"""
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"])], None, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable and plan.items[0].reason in (G.OTHER_PACKAGES, G.MULTI_TIER)
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"])], {"policies": {}}, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable


# ---------------------------------------------------------------- 多包展开：E1

E1_TEXT = ("政策 1：XA_Alpha 用户充一个月送一个月。政策 2：XA_Beta 用户充一个月送一个月。"
           "政策 3：XB_Alpha 用户充一个月送一个月。用户充其他包亦享受本政策。")
E1_QUOTE = "用户充其他包亦享受本政策"
NAMED = (["XA_Alpha"], ["XA_Beta"], ["XB_Alpha"])


def _e1(rows, *, tiers=True):
    entry = {"package_scope": _scope("E1", E1_QUOTE), "packages": [{"current_package": r, "basis": "本封点名并集"}
                                                                    for r in rows]}
    if tiers:
        entry["tiers"] = [_tier(30, 30, "充一个月送一个月")]
    return {"policies": {"0": entry}}


def test_e1_expands_to_own_platform_union_when_history_is_one_platform():
    history = {0: [_row("XA_Alpha"), _row("XA_Beta"), _row("XA_Delta")]}
    plan, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(["XA_Alpha", "XA_Beta"]), _parsed(*NAMED),
                               history)
    check = expansion.items[0]
    assert check.block is None
    assert check.changes["packages"][0] == [_row("XA_Alpha"), _row("XA_Beta")]
    # 写回前拟写入值仍是 1 行：guard 比对期望值不符即不建（重新核对未完成）。
    assert plan.items[0].reason == G.EXPAND_REPLAN
    done = dataclasses.replace(_item(0, ["XA_Alpha", "XA_Beta"]))
    plan = G.guard_plan(Plan((done,)), _parsed(*NAMED), E1_TEXT, expansion)
    assert plan.items[0].buildable
    # 替身历史是普通列表（不带日期）：日期写「未知」，口径按包名前缀判。
    assert "节目包按本封点名包并集展开：单平台 2 行（同公司 未知 同类型政策为单平台）" in plan.items[0].adjustments
    assert not any(line.startswith("节目包按申请所列") for line in plan.items[0].adjustments)


def test_e1_expands_to_both_platforms_when_history_spans_two():
    history = {0: [_row("XA_Alpha"), _row("XB_Alpha")]}
    _, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(["XA_Alpha", "XA_Beta", "XB_Alpha"]),
                            _parsed(*NAMED), history)
    assert expansion.items[0].block is None
    assert "节目包按本封点名包并集展开：多平台 3 行（同公司 未知 同类型政策为多平台）" in expansion.items[0].lines


def test_e1_history_set_is_the_second_candidate():
    history = {0: [_row("XA_Alpha"), _row("XB_Alpha")]}   # 跨两平台：候选一为全部 3 个；候选二为历史 2 个
    _, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(["XA_Alpha", "XB_Alpha"]), _parsed(*NAMED),
                            history)
    assert expansion.items[0].block is None
    assert expansion.items[0].lines[0] == "节目包按同公司 未知 同类型政策展开：多平台 2 行"


@pytest.mark.parametrize("rows, history, reason", [
    (["XA_Alpha"], {0: [_row("XA_Alpha"), _row("XB_Alpha")]}, G.EXPAND_MISMATCH),     # 少行：两个候选都对不上
    (["XA_Alpha", "XA_Beta", "XA_Omega"], {0: [_row("XA_Alpha")]}, G.EXPAND_OUT_OF_BOUND),  # 超出本封点名并集
    (["XA_Beta"], {0: [_row("XA_Beta")]}, G.EXPAND_OUT_OF_BOUND),                    # 漏了本条原列的包
    (["XA_Alpha", "XA_Beta"], {}, G.EXPAND_NO_HISTORY),                                # 公司无同类型历史
    (["XA_Alpha", "XA_Beta"], {0: None}, G.EXPAND_NO_HISTORY),                         # 历史读取失败
])
def test_e1_blocks(rows, history, reason):
    plan, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(rows), _parsed(*NAMED), history)
    assert expansion.items[0].block == reason
    assert not plan.items[0].buildable and plan.items[0].reason == reason


def test_e1_union_excludes_model_filled_packages():
    """本封点名并集只取解析查实的包：模型补全的节目包不算上界。"""
    history = {0: [_row("XA_Alpha"), _row("XA_Beta")]}
    _, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(["XA_Alpha", "XA_Beta"]),
                            _parsed(*NAMED, filled={1}), history)
    assert expansion.items[0].block == G.EXPAND_OUT_OF_BOUND


@pytest.mark.parametrize("scope", ["E2", "uncertain"])
def test_e2_and_uncertain_go_to_manual(scope):
    text = "本次活动任意包均可参加，充一个月送一个月。"
    reply = {"policies": {"0": {"package_scope": _scope(scope, "任意包均可参加"),
                                "tiers": [_tier(30, 30, "充一个月送一个月")]}}}
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"])], reply, _parsed(["XA_Alpha"]), {0: [_row("XA_Alpha")]})
    assert plan.items[0].reason == G.SCOPE_MANUAL


# ---------------------------------------------------------------- 多档

TIER_TEXT = "充值一个月赠送一个月，充值一周赠送一周，允许多买多赠。另档：充值一周赠送二十三天。"


def _tiers(*tiers, scope="none"):
    return {"policies": {"0": {"package_scope": _scope(scope), "tiers": list(tiers)}}}


def test_proportional_tiers_become_shortest_with_repeat_bonus():
    reply = _tiers(_tier(30, 30, "充值一个月赠送一个月"), _tier(7, 7, "充值一周赠送一周"))
    plan, expansion = _guarded(TIER_TEXT, [_item(0, ["XA_Alpha"], 30, 30, repeat="否")], reply,
                               _parsed(["XA_Alpha"]))
    check = expansion.items[0]
    assert check.block is None
    assert {k: v for k, (v, _) in check.changes.items()} == {"recharge_days": 7, "gift_days": 7, "repeat_bonus": "是"}
    assert plan.items[0].reason == G.EXPAND_REPLAN       # 未写回前不建
    done = _item(0, ["XA_Alpha"], 7, 7, repeat="是")
    plan = G.guard_plan(Plan((done,)), _parsed(["XA_Alpha"]), TIER_TEXT, expansion)
    assert plan.items[0].buildable
    assert "多档充值（7/7、30/30 天，按比例）落成最短档 7/7 天 + 多买多送=是，生效倍数 1" in plan.items[0].adjustments
    # 固定格式与固定依据（不写申请原文，F4.1b）。
    assert G.TIER_FORM_LINE == "多档按最短档+多买多送配置（依据：原文多档按比例）"
    assert G.TIER_FORM_LINE in plan.items[0].adjustments
    assert not any(G.quoted(line.split("（依据：")[-1].rstrip("）"), TIER_TEXT)
                   for line in plan.items[0].adjustments if line.startswith("多档按"))


@pytest.mark.parametrize("tiers, values, reason", [
    # 不按比例：每档一条政策，本条含两档即转人工（不自动拆分）。
    ([_tier(30, 30, "充值一个月赠送一个月"), _tier(7, 23, "充值一周赠送二十三天")], (30, 30, 1), G.TIER_SPLIT),
    # 同一充值天数对应不同赠送天数：互相矛盾。
    ([_tier(30, 30, "充值一个月赠送一个月"), _tier(30, 7, "充值一个月赠送一个月，充值一周赠送一周")], (30, 30, 1),
     G.TIER_CONFLICT),
    # 换算不成整数天。
    ([_tier(30, 7.5, "充值一个月赠送一个月")], (30, 30, 1), G.TIER_CONFLICT),
    # 单档与本条天数不一致（如补全多送一个月）。
    ([_tier(30, 30, "充值一个月赠送一个月")], (30, 60, 1), G.TIER_MISMATCH),
    # 不放宽生效倍数为 1。
    ([_tier(30, 30, "充值一个月赠送一个月"), _tier(7, 7, "充值一周赠送一周")], (1, 1, 7), G.TIER_MULTIPLIER),
])
def test_tier_blocks(tiers, values, reason):
    r, g, m = values
    plan, expansion = _guarded(TIER_TEXT, [_item(0, ["XA_Alpha"], r, g, multiplier=m)], _tiers(*tiers),
                               _parsed(["XA_Alpha"]))
    assert expansion.items[0].block == reason and plan.items[0].reason == reason


def test_tier_quote_must_state_the_days():
    """引句里写不出该档天数：按没有说明处理（触发多档即不建）。"""
    plan, _ = _guarded(TIER_TEXT, [_item(0, ["XA_Alpha"])], _tiers(_tier(7, 7, "充值一个月赠送一个月")),
                       _parsed(["XA_Alpha"]))
    assert plan.items[0].reason == G.MULTI_TIER


def test_full_month_wording_counts_as_thirty_days():
    assert 30 in G.quote_days("甲包充值足月直升乙包")


def test_watch_total_counts_as_gift():
    """总可看时长只用于单档且须有「看」类词（收敛轮 C1）；多档写总可看时长按没有说明处理。"""
    text = "充1个月看2个月。"
    reply = _tiers(_tier(30, 30, "充1个月看2个月"))
    _, expansion = _guarded(text, [_item(0, ["XA_Alpha"])], reply, _parsed(["XA_Alpha"]))
    assert expansion.items[0].block is None and expansion.items[0].tiers_ok
    text = "充1个月看2个月，充2个月看4个月。"
    reply = _tiers(_tier(30, 30, "充1个月看2个月"), _tier(60, 60, "充2个月看4个月"))
    plan, expansion = _guarded(text, [_item(0, ["XA_Alpha"])], reply, _parsed(["XA_Alpha"]))
    assert not expansion.items[0].tiers_ok and plan.items[0].reason == G.MULTI_TIER


# ---------------------------------------------------------------- 引句须逐字出现在原文里

def test_scope_quote_not_in_text_blocks():
    reply = _e1(["XA_Alpha", "XA_Beta"])
    reply["policies"]["0"]["package_scope"]["quote"] = "其他包也一律享受"   # 原文没有这句
    plan, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], reply, _parsed(*NAMED),
                               {0: [_row("XA_Alpha"), _row("XA_Beta")]})
    assert not expansion.items[0].scope_ok
    assert plan.items[0].reason == G.OTHER_PACKAGES


def test_tier_quote_not_in_text_blocks():
    plan, _ = _guarded(TIER_TEXT, [_item(0, ["XA_Alpha"])],
                       _tiers(_tier(30, 30, "充值一个月赠送一个月"), _tier(7, 7, "充一周再送一周")),
                       _parsed(["XA_Alpha"]))
    assert plan.items[0].reason == G.MULTI_TIER


def test_quote_normalised_like_the_trigger():
    assert G.quoted("用户充其他包亦享受", "用戶充其他包\n亦享受")
    assert not G.quoted("", "任意") and not G.quoted(None, "任意")


def test_scope_needs_at_least_one_statement_in_letter():
    """整封触发了范围用语：各条都填 none（没人认领这句）即视为没有说明。"""
    items = [_item(0, ["XA_Alpha"]), _item(1, ["XA_Beta"])]
    reply = {"policies": {str(i): {"package_scope": _scope("none"), "tiers": [_tier(30, 30, "充一个月送一个月")]}
                          for i in (0, 1)}}
    plan, _ = _guarded(E1_TEXT, items, reply, _parsed(*NAMED[:2]))
    assert [i.reason for i in plan.items] == [G.OTHER_PACKAGES, G.OTHER_PACKAGES]


def test_new_reasons_are_categorised():
    for reason in G.blocked_reasons().values():
        assert reason_category(reason) == NEEDS_REVIEW
        assert block_category(reason) == "需人工确认取值"


def test_untriggered_letter_needs_no_statement():
    text = "充值 30 天送 3 天"
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"], 30, 3)], None, _parsed(["XA_Alpha"]))
    assert plan.items[0].buildable


# ---------------------------------------------------------------- 模型端口

def test_expand_prompt_is_second_part_of_fill_prompt():
    filler = FL.ModelFiller(lambda s, u: "", "私有补全提示")
    assert filler.system == "私有补全提示"
    assert "package_scope" in filler.expand_system and "E1" in filler.expand_system
    from pathlib import Path
    text = (Path(FL.__file__).resolve().parents[3] / "rules" / "fill-prompt.md").read_text(encoding="utf-8")
    head, tail = FL.split_prompt(text)
    assert "package_scope" not in head and "missing" in head


def test_expand_reply_parsing():
    assert FL.parse_expand_reply("不是 JSON") is None
    assert FL.parse_expand_reply('{"x": 1}') is None
    assert FL.parse_expand_reply('前言 {"policies": {"0": {}}} 后记') == {"policies": {"0": {}}}
    boom = FL.ModelFiller(lambda s, u: (_ for _ in ()).throw(RuntimeError("合成")), "sys")
    assert boom.expand({"application": "x"}) is None


# ---------------------------------------------------------------- 端到端（合成 Flow，写回后重新 plan）

class ExpandFiller:
    """FillPort 替身：fill 不补；expand 记下请求并按给定回复返回。"""

    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    def fill(self, request):
        return None

    def expand(self, payload):
        self.requests.append(json.loads(json.dumps(payload, ensure_ascii=False)))
        return _complete(self.reply)


class ExpandFlow(FakeFlow):
    """在合成 Flow 的拟写入值里带上节目包与天数：写回过的取草稿 export 的值，没写回的取解析值。"""

    def __init__(self, packages):
        super().__init__()
        self.packages = packages
        self.history_rows = [_row("XA_Alpha"), _row("XA_Beta")]

    def history_packages(self, export, index, company, today=None):
        """与 mingdao.flow.Flow.history_packages 同签名的只读替身。"""
        self.calls.append(("history_packages", index, company, today))
        rows = F.HistoryRows(self.history_rows)
        rows.created, rows.scope = "2031-04-15", F.platform_scope(r["current_package"] for r in rows)
        return rows

    def plan(self, export, mode, company):
        out = []
        for result in super().plan(export, mode, company):
            if isinstance(result, F.Buildable):
                item = result.item
                row = export["drafts"][item.index]

                def pick(name, default):
                    value = row.get(name)
                    return value.get("value") if isinstance(value, dict) else default

                values = {**item.values, "packages": pick("packages", [_row(p) for p in self.packages[item.index]]),
                          "recharge_days": pick("recharge_days", 30), "gift_days": pick("gift_days", 30),
                          "repeat_bonus": pick("repeat_bonus", "否"), "effective_multiplier": 1}
                result = dataclasses.replace(result, item=dataclasses.replace(item, values=values))
            out.append(result)
        return out


@pytest.fixture
def expand_world(tmp_path, monkeypatch):
    packages = {0: ["XA_Alpha"], 1: ["XA_Beta"], 2: ["XB_Alpha"]}
    original = e2e_fakes._validated

    def validated(drafts, today):
        from qianshu.draft import DraftField, PackageRow

        policies = original(drafts, today)
        return tuple(dataclasses.replace(p, draft=dataclasses.replace(
            p.draft, packages=DraftField(value=[PackageRow(current_package=name, gift_package=f"{name}_copy")
                                                for name in packages[i]])))
            for i, p in enumerate(policies))

    monkeypatch.setattr(e2e_fakes, "_validated", validated)
    world = E2E(tmp_path)
    world.pipeline.real_validate = True
    world.flow = ExpandFlow(packages)
    world.flow.clock = lambda: world.clock().timestamp()
    yield world
    world.ledger.close()


E2E_CONTENT = "充值一个月赠送一个月,充值一周赠送一周,用户充其他包亦享受"


def _e2e_reply(rows_for_0):
    def entry(rows):
        return {"package_scope": _scope("E1", "用户充其他包亦享受"),
                "packages": [{"current_package": r, "basis": "本封点名并集"} for r in rows],
                "tiers": [_tier(30, 30, "充值一个月赠送一个月"), _tier(7, 7, "充值一周赠送一周")]}
    return {"policies": {"0": entry(rows_for_0), "1": entry(["XA_Alpha", "XA_Beta"]), "2": entry(["XB_Alpha"])}}


def _specs():
    return [Spec(f"XA_tag_{n}", content=E2E_CONTENT, **FUTURE) for n in range(3)]


def test_e2e_live_expands_packages_and_keeps_week_tier(expand_world):
    world = expand_world
    world.filler = ExpandFiller(_e2e_reply(["XA_Alpha", "XA_Beta"]))
    world.application("<a1@example.org>", _specs())
    world.mail.reply("<r1@example.com>", "<a1@example.org>", text="同意")
    world.run()
    [request] = world.filler.requests
    assert sorted(request["named_packages"]) == ["XA_Alpha", "XA_Beta", "XB_Alpha"]
    assert request["company_history_packages"]["0"] == ["XA_Alpha", "XA_Beta"]
    created = [call[1] for call in world.flow.calls if call[0] == "create"]
    # 历史只在一个平台：各条按本平台的本封点名包展开（本平台两包 / 另一平台只有自己），并落成 7/7 + 多买多送。
    assert sorted(created) == ["XA_tag_0", "XA_tag_1", "XA_tag_2"]
    text = "\n".join(world.sent)
    # 群汇报走现有遮盖（存档遮盖 + 号码遮盖）后，历史日期与平台口径仍可读，展开行里没有包名。
    assert "节目包按本封点名包并集展开：单平台 2 行（同公司 2031-04-15 同类型政策为单平台）" in text
    assert "节目包按本封点名包并集展开：单平台 1 行（同公司 2031-04-15 同类型政策为单平台）" in text
    assert "落成最短档 7/7 天 + 多买多送=是" in text
    assert G.TIER_FORM_LINE in text


def test_e2e_row_mismatch_goes_to_manual(expand_world):
    world = expand_world
    world.filler = ExpandFiller(_e2e_reply(["XA_Alpha", "XB_Alpha"]))   # 跨平台但历史只在一个平台：两个候选都对不上
    world.application("<a1@example.org>", _specs())
    world.mail.reply("<r1@example.com>", "<a1@example.org>", text="同意")
    world.run()
    created = [call[1] for call in world.flow.calls if call[0] == "create"]
    assert sorted(created) == ["XA_tag_1", "XA_tag_2"]
    assert G.EXPAND_MISMATCH in "\n".join(world.sent)


def test_e2e_drill_makes_no_writes(expand_world):
    world = expand_world
    world.mode, world.live_since = "dryrun", None
    world.filler = ExpandFiller(_e2e_reply(["XA_Alpha", "XA_Beta"]))
    world.application("<a1@example.org>", _specs())
    world.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    world.run()
    [record] = [json.loads(p.read_text()) for p in (world.tmp / "drill").glob("*.json") if p.name != "summary.json"]
    by_name = {item["name"]: item for item in record["items"]}
    assert by_name["XA_tag_0"]["buildable"] is True
    assert [row["current_package"] for row in by_name["XA_tag_0"]["values"]["packages"]] == ["XA_Alpha", "XA_Beta"]
    assert by_name["XA_tag_0"]["values"]["recharge_days"] == 7
    for kind in ("create", "readback", "delete"):
        assert world.flow.count(kind) == 0
    assert world.publish.calls == []


def test_e2e_model_without_statement_blocks_whole_trigger(expand_world):
    world = expand_world
    world.filler = ExpandFiller(None)    # 模型调用失败或回复不是 JSON
    world.application("<a1@example.org>", _specs())
    world.mail.reply("<r1@example.com>", "<a1@example.org>", text="同意")
    world.run()
    assert [call for call in world.flow.calls if call[0] == "create"] == []
    assert G.OTHER_PACKAGES in "\n".join(world.sent)


def test_e2e_history_packages_called_with_decision_day_through_adapter(expand_world):
    world = expand_world
    world.mode, world.live_since = "dryrun", None
    world.filler = ExpandFiller(_e2e_reply(["XA_Alpha", "XA_Beta"]))
    world.application("<a1@example.org>", _specs())
    sent_at = T0 - timedelta(days=3)
    world.mail.reply("<r1@example.com>", "<a1@example.org>", when=sent_at)
    world.run()
    calls = [call for call in world.flow.calls if call[0] == "history_packages"]
    # 同公司同类型只查一次；判定日为同意回复日（演练档）。
    assert len(calls) == 1 and calls[0][3] == sent_at.date()


def test_drill_once_read_only_port_allows_history_packages_without_writes(expand_world):
    """drill_once 的只读白名单放行 history_packages；整封演练走这个方法时写入计数全部为 0。"""
    from collections import Counter

    from qianshu.approval import drill_once as DO

    world = expand_world
    world.mode, world.live_since = "dryrun", None
    world.filler = ExpandFiller(_e2e_reply(["XA_Alpha", "XA_Beta"]))
    world.application("<a1@example.org>", _specs())
    world.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    writes = Counter({key: 0 for key in DO.WRITE_KEYS})
    engine = world.engine()
    DO.seal(engine, writes)
    assert "history_packages" in DO.ReadOnlyMingdao.READS
    engine.run_once()
    assert any(call[0] == "history_packages" for call in world.flow.calls)
    [record] = [json.loads(p.read_text()) for p in (world.tmp / "drill").glob("*.json") if p.name != "summary.json"]
    assert {item["name"]: item["buildable"] for item in record["items"]}["XA_tag_0"] is True
    assert sum(writes.values()) == 0
    for kind in ("create", "readback", "delete"):
        assert world.flow.count(kind) == 0
    # 只读端口上写方法照旧计数并抛错。
    with pytest.raises(DO.WriteBlocked):
        engine.mingdao.create(None, None)
    assert writes["mingdao_create"] == 1


def test_adapter_history_packages_only_forwards_read(tmp_path):
    """适配器只转发 Flow 的只读方法；拿不到 ref / 国家时给 None，不触碰任何写方法。"""
    flow = ExpandFlow({0: ["XA_Alpha"]})
    adapter = MingdaoAdapter(flow)
    item = PlanItem(key="0", name="XA", country=None, policy_type=None, benefit_type=None, values={},
                    buildable=True, payload=SimpleNamespace(ref=SimpleNamespace(export={"drafts": []}, index=0)))
    assert adapter.history_packages(item, "甲国") == [_row("XA_Alpha"), _row("XA_Beta")]
    assert adapter.history_packages(item, None) is None
    assert adapter.history_packages(dataclasses.replace(item, payload=None), "甲国") is None
    assert [c[0] for c in flow.calls] == ["history_packages"]
    assert flow.forbidden == []


def test_package_written_for_item_but_missing_from_rows_goes_to_manual():
    """原文为本条写了另一个包（如充甲包、看乙包），解析只取了一行：模型列出缺的包即转人工，不按少写的行建。"""
    text = "所有节目包用户：充值两个月 XA_Alpha，看两个月 XA_Beta。"
    reply = {"policies": {"0": {"package_scope": _scope("O", "所有节目包用户"), "missing_packages": ["XA_Alpha"],
                                "tiers": [_tier(60, 60, "充值两个月 XA_Alpha，看两个月")]}}}
    plan, _ = _guarded(text, [_item(0, ["XA_Beta"], 60, 60)], reply, _parsed(["XA_Beta"]))
    assert plan.items[0].reason == G.LISTED_MISSING
    reply["policies"]["0"]["missing_packages"] = []
    plan, _ = _guarded(text, [_item(0, ["XA_Beta"], 60, 60)], reply, _parsed(["XA_Beta"]))
    assert plan.items[0].buildable


# ---------------------------------------------------------------- 修复轮（PR #272 审核第 1 轮）：F1–F7，全部合成写法

def _parsed_rows(*row_lists, companies=None):
    """Parsed 替身：每条草稿的节目包行为 (当前包, 受赠包) 列表；companies 给出各条草稿的「公司」值。"""
    export = {"drafts": [{"field_results": {"packages": {"source": "查表派生"}}} for _ in row_lists]}
    drafts = tuple(SimpleNamespace(policy=SimpleNamespace(draft=SimpleNamespace(
        packages=SimpleNamespace(value=[SimpleNamespace(current_package=c, gift_package=g) for c, g in rows]),
        company=SimpleNamespace(value=(companies or {}).get(i)))), export=export)
        for i, rows in enumerate(row_lists))
    return Parsed(drafts)


# F1：多档引句须独立证明赠送天数（按次数计，不让充值数兼作赠送数；混入别档时长即无效）

def test_f1_gift_days_cannot_reuse_recharge_days():
    text = "充值一个月赠送一个月，充值一周赠送三天。"
    reply = _tiers(_tier(30, 30, "充值一个月赠送一个月"), _tier(7, 7, "充值一周赠送三天"))
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"], 7, 7)], reply, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable and plan.items[0].reason == G.MULTI_TIER


def test_f1_recharge_only_quote_does_not_prove_tier():
    text = "充值一个月赠送一个月，充值一周赠送一周。"
    reply = _tiers(_tier(30, 30, "充值一个月赠送一个月"), _tier(7, 7, "充值一周"))
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"], 7, 7)], reply, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable and plan.items[0].reason == G.MULTI_TIER


def test_f1_unequal_tiers_reported_as_equal_not_built():
    text = "充7天送1天，充30天送2天。"
    reply = _tiers(_tier(7, 7, "充7天送1天"), _tier(30, 30, "充30天送2天"))
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"], 7, 7)], reply, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable and plan.items[0].reason == G.MULTI_TIER


def test_f1_tier_quote_counting_rules():
    assert G.tier_quoted("充值一个月赠送一个月", 30, 30)
    assert G.tier_quoted("充1个月看2个月", 30, 30)              # 写出总可看时长 r+g
    assert not G.tier_quoted("充值一周赠送三天", 7, 7)
    assert not G.tier_quoted("充值一个月赠送一个月，充值一周赠送一周", 30, 30)   # 混入别档时长
    assert G.quote_durations("充值一周赠送二十三天") == [7, 23]


# F2：整封原文的充值时长须被本封政策的充值档合起来覆盖

def test_f2_omitted_tier_blocks_letter():
    # 本条引句所在原句只有 7 天档（C2 过），另一句的 30 天档没人认领，由整封覆盖拦下。
    text = "充7天送7天。另有充30天送5天的档。"
    reply = _tiers(_tier(7, 7, "充7天送7天"))
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"], 7, 7)], reply, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable and plan.items[0].reason == G.TIER_UNCLAIMED


def test_f2_single_tier_policies_covering_together_pass():
    text = "政策一：甲包充7天送7天。政策二：乙包充30天送5天。"
    items = [_item(0, ["XA_Alpha"], 7, 7), _item(1, ["XA_Beta"], 30, 5)]
    reply = {"policies": {"0": {"package_scope": _scope("none"), "tiers": [_tier(7, 7, "充7天送7天")]},
                          "1": {"package_scope": _scope("none"), "tiers": [_tier(30, 5, "充30天送5天")]}}}
    plan, _ = _guarded(text, items, reply, _parsed(["XA_Alpha"], ["XA_Beta"]))
    assert [i.buildable for i in plan.items] == [True, True]


def test_f2_day_range_is_not_an_unclaimed_tier():
    assert G.recharge_durations(MISBLOCK_RANGE) == {30}


# F3：G 少写行、missing_packages 异常、范围引句须含范围用语

G_TEXT = "续费任意包（XA_Alpha、XA_Beta）均适用，充一个月送一个月。"


def test_f3_listed_package_missing_from_rows_goes_to_manual():
    entry = {"package_scope": _scope("G", "续费任意包（XA_Alpha、XA_Beta）均适用"),
             "packages": [{"current_package": "XA_Alpha"}, {"current_package": "XA_Beta"}],
             "missing_packages": [], "tiers": [_tier(30, 30, "充一个月送一个月")]}
    plan, _ = _guarded(G_TEXT, [_item(0, ["XA_Alpha"])], {"policies": {"0": entry}}, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable and plan.items[0].reason == G.LISTED_MISSING


def test_missing_packages_not_a_list_goes_to_manual():
    for missing in ("无", None, {"XA_Beta": 1}):
        entry = {"package_scope": _scope("none"), "missing_packages": missing,
                 "tiers": [_tier(30, 30, "充一个月送一个月")]}
        if missing is None:
            entry.pop("missing_packages")
        plan, _ = _guarded(MISBLOCK_USERS, [_item(0, ["XA_Alpha"])],
                           {"policies": {"0": {**entry, "package_scope": _scope("O", "所有节目包用户均罚停三至六个月")}}},
                           _parsed(["XA_Alpha"]), raw=True)
        assert plan.items[0].reason == G.LISTED_MISSING, missing


def test_f3_scope_quote_must_contain_scope_phrase():
    text = "所有节目包用户均罚停三至六个月，本政策 XA_Alpha 用户充一个月送一个月。"
    reply = {"policies": {"0": {"package_scope": _scope("O", "政策"), "tiers": [_tier(30, 30, "充一个月送一个月")]}}}
    plan, expansion = _guarded(text, [_item(0, ["XA_Alpha"])], reply, _parsed(["XA_Alpha"]))
    assert not expansion.items[0].scope_ok
    assert not plan.items[0].buildable and plan.items[0].reason == G.OTHER_PACKAGES


# F4：范围引句里的排除写法

EXCL_TEXT = ("政策 1：XA_Alpha 用户充一个月送一个月，其他包亦适用，但不含 XA_Beta。"
             "政策 2：XA_Beta 用户充一个月送一个月。")


def _excl_reply(quote, rows):
    return {"policies": {"0": {"package_scope": _scope("E1", quote),
                               "packages": [{"current_package": r} for r in rows],
                               "tiers": [_tier(30, 30, "充一个月送一个月")]}}}


def test_f4_excluded_package_not_written_by_union():
    reply = _excl_reply("XA_Alpha 用户充一个月送一个月，其他包亦适用，但不含 XA_Beta", ["XA_Alpha", "XA_Beta"])
    plan, expansion = _guarded(EXCL_TEXT, [_item(0, ["XA_Alpha"]), _item(1, ["XA_Beta"])], reply,
                               _parsed(["XA_Alpha"], ["XA_Beta"]), {0: [_row("XA_Alpha")]})
    assert expansion.items[0].block == G.EXPAND_EXCLUDED and not plan.items[0].buildable


def test_f4_unverifiable_exclusion_goes_to_manual():
    text = EXCL_TEXT.replace("但不含 XA_Beta", "但不含 XA_Zeta")
    reply = _excl_reply("其他包亦适用，但不含 XA_Zeta", ["XA_Alpha"])
    _, expansion = _guarded(text, [_item(0, ["XA_Alpha"]), _item(1, ["XA_Beta"])], reply,
                            _parsed(["XA_Alpha"], ["XA_Beta"]), {0: [_row("XA_Alpha")]})
    assert expansion.items[0].block == G.EXPAND_EXCLUDED


def test_f4_exclusion_segments():
    assert G.excluded_segments("其他包亦适用，但不含 XA_Beta") == [" XA_Beta"]
    assert G.excluded_segments("除 XA_Beta 以外其他包均可")[0].strip().startswith("XA_Beta")
    assert G.excluded_segments("解除限制后其他包均可") == []


# F5：专用包不经别的政策混进展开

SPECIAL_TEXT = "政策 1：XA_Alpha 用户充一个月送一个月，用户充其他包亦享受本政策。政策 2：XA_Free 用户充一个月送一个月。"


def test_f5_special_package_not_in_named_union():
    parsed = _parsed(["XA_Alpha"], ["XA_Free"])
    assert set(G.named_packages(parsed)) == {"xa_alpha"}
    reply = {"policies": {"0": {"package_scope": _scope("E1", "用户充其他包亦享受本政策"),
                                "packages": [{"current_package": "XA_Alpha"}, {"current_package": "XA_Free"}],
                                "tiers": [_tier(30, 30, "充一个月送一个月")]}}}
    plan, expansion = _guarded(SPECIAL_TEXT, [_item(0, ["XA_Alpha"]), _item(1, ["XA_Free"])], reply, parsed,
                               {0: [_row("XA_Alpha")]})
    assert expansion.items[0].block is not None and not plan.items[0].buildable


def test_f5_own_special_row_goes_to_manual():
    reply = {"policies": {"0": {"package_scope": _scope("E1", "用户充其他包亦享受本政策"),
                                "packages": [{"current_package": "XA_Free"}, {"current_package": "XA_Alpha"}],
                                "tiers": [_tier(30, 30, "充一个月送一个月")]}}}
    _, expansion = _guarded(SPECIAL_TEXT, [_item(0, ["XA_Free"]), _item(1, ["XA_Alpha"])], reply,
                            _parsed(["XA_Free"], ["XA_Alpha"]), {0: [_row("XA_Alpha")]})
    assert expansion.items[0].block == G.EXPAND_SPECIAL


# F6：展开只借当前包名，受赠包按本条优惠类型重定；重新核对比较完整的包对

GIFT_TEXT = "政策 1：XA_Alpha 用户充一个月送一个月，用户充其他包亦享受本政策。政策 2：XA_Beta 用户充一个月升级。"
GIFT_REPLY = {"policies": {"0": {"package_scope": _scope("E1", "用户充其他包亦享受本政策"),
                                 "packages": [{"current_package": "XA_Alpha"}, {"current_package": "XA_Beta"}],
                                 "tiers": [_tier(30, 30, "充一个月送一个月")]}}}


def test_f6_gift_duration_expansion_uses_own_copy_not_borrowed_gift():
    parsed = _parsed_rows([("XA_Alpha", "XA_Alpha_copy")], [("XA_Beta", "XA_Gamma_copy")])
    items = [_item(0, ["XA_Alpha"]), _item(1, ["XA_Beta"], benefit="升级权益")]
    _, expansion = _guarded(GIFT_TEXT, items, GIFT_REPLY, parsed, {0: [_row("XA_Alpha")]})
    assert expansion.items[0].expect["packages"] == [_row("XA_Alpha"), _row("XA_Beta")]


def test_f6_replan_compares_full_pairs():
    parsed = _parsed_rows([("XA_Alpha", "XA_Alpha_copy")], [("XA_Beta", "XA_Gamma_copy")])
    items = [_item(0, ["XA_Alpha"]), _item(1, ["XA_Beta"], benefit="升级权益")]
    _, expansion = _guarded(GIFT_TEXT, items, GIFT_REPLY, parsed, {0: [_row("XA_Alpha")]})
    done = dataclasses.replace(items[0], values={**items[0].values, "packages": [
        _row("XA_Alpha"), _row("XA_Beta", "XA_Gamma_copy")]})
    plan = G.guard_plan(Plan((done, items[1])), parsed, GIFT_TEXT, expansion)
    assert plan.items[0].reason == G.EXPAND_REPLAN
    good = dataclasses.replace(done, values={**done.values, "packages": [_row("XA_Alpha"), _row("XA_Beta")]})
    assert G.guard_plan(Plan((good, items[1])), parsed, GIFT_TEXT, expansion).items[0].buildable


# F7：历史查询按本条草稿查实的公司缓存

def test_f7_history_cache_keyed_by_draft_company():
    calls = []

    def lookup(item, country, today):
        company = parsed.drafts[item.draft_index].policy.draft.company.value
        calls.append(company)
        return [_row(f"XA_{company}")]

    parsed = _parsed_rows([("XA_Alpha", None)], [("XA_Beta", None)], [("XA_Gamma", None)],
                          companies={0: "Jia", 1: "Yi", 2: "Jia"})
    engine = SimpleNamespace(mingdao=SimpleNamespace(history_packages=lookup))
    items = [_item(i, ["XA_Alpha"]) for i in range(3)]       # 三条的整封国家、政策类型、优惠类型都相同
    out = FL._history_packages(engine, items, parsed, T0.date())
    assert out[0] == [_row("XA_Jia")] and out[1] == [_row("XA_Yi")] and out[2] == [_row("XA_Jia")]
    assert calls == ["Jia", "Yi"]


# ---------------------------------------------------------------- 收敛轮（PR #272 第 2 轮复核，G735）：C1–C5，触发输入取自复核原例（合成）

def test_c1_gift_written_as_gift_is_not_total_watch_time():
    """「充 7 天送 14 天，充 30 天送 60 天」误报 7/7、30/30：14、60 写的是赠送，不能当合计可看时长。"""
    text = "充7天送14天，充30天送60天。"
    reply = _tiers(_tier(7, 7, "充7天送14天"), _tier(30, 30, "充30天送60天"))
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"], 7, 7)], reply, _parsed(["XA_Alpha"]))
    assert not plan.items[0].buildable and plan.items[0].reason == G.MULTI_TIER
    assert not G.tier_quoted("充7天送14天", 7, 7, single=True)      # 单档也须有「看」类词
    assert G.tier_quoted("充7天可看14天", 7, 7, single=True)
    assert not G.tier_quoted("充7天可看14天", 7, 7, single=False)


def test_c2_other_policy_cannot_claim_this_policys_tier():
    """甲包两档 7/7、30/5，乙包只有 30/5；模型给甲只报 7/7、给乙报 30/5：甲漏档转人工，乙照建。"""
    text = "甲包用户充7天送7天，充30天送5天。乙包用户充30天送5天。"
    items = [_item(0, ["XA_Alpha"], 7, 7), _item(1, ["XA_Beta"], 30, 5)]
    reply = {"policies": {"0": {"package_scope": _scope("none"), "tiers": [_tier(7, 7, "充7天送7天")]},
                          "1": {"package_scope": _scope("none"), "tiers": [_tier(30, 5, "乙包用户充30天送5天")]}}}
    plan, _ = _guarded(text, items, reply, _parsed(["XA_Alpha"], ["XA_Beta"]))
    assert plan.items[0].reason == G.TIER_ITEM_UNCLAIMED and plan.items[1].buildable


def test_c2_quote_not_locatable_in_one_sentence_goes_to_manual():
    text = "甲包用户充7天送7天。充30天送30天。"
    reply = _tiers(_tier(7, 7, "甲包用户充7天送7天。充30天送30天"), _tier(30, 30, "充30天送30天"))
    plan, _ = _guarded(text, [_item(0, ["XA_Alpha"], 7, 7)], reply, _parsed(["XA_Alpha"]))
    assert plan.items[0].reason in (G.TIER_ITEM_UNCLAIMED, G.MULTI_TIER) and not plan.items[0].buildable


def test_c2_regression_080_misblock_separate_single_tier_policies_pass():
    """080 误拦第 1 类：多条政策分句各写一档，仍须能通过。"""
    items = [_item(0, ["XA_Alpha"], 30, 30), _item(1, ["XA_Beta"], 7, 7)]
    reply = {"policies": {"0": {"package_scope": _scope("none"), "tiers": [_tier(30, 30, "充一个月送一个月")]},
                          "1": {"package_scope": _scope("none"), "tiers": [_tier(7, 7, "充一周送一周")]}}}
    plan, _ = _guarded(MISBLOCK_TIERS, items, reply, _parsed(["XA_Alpha"], ["XA_Beta"]))
    assert [i.buildable for i in plan.items] == [True, True]


def test_c3_unverifiable_listed_item_goes_to_manual():
    """引句列「XA_Alpha、XA_Beta」，草稿、历史、模型包列表都只有 XA_Alpha，missing_packages=[]：转人工。"""
    entry = {"package_scope": _scope("G", "续费任意包（XA_Alpha、XA_Beta）均适用"),
             "packages": [{"current_package": "XA_Alpha"}], "missing_packages": [],
             "tiers": [_tier(30, 30, "充一个月送一个月")]}
    plan, _ = _guarded(G_TEXT, [_item(0, ["XA_Alpha"])], {"policies": {"0": entry}}, _parsed(["XA_Alpha"]),
                       {0: [_row("XA_Alpha")]})
    assert not plan.items[0].buildable and plan.items[0].reason == G.LISTED_MISSING
    assert G.enumerated("续费任意包（XA_Alpha、XA_Beta）均适用") == ["XA_Alpha", "XA_Beta"]


def test_c4_exclusion_read_from_whole_sentence_not_only_quote():
    """模型只摘「其他包亦适用」半句，排除写法在整句里：仍须拦下。"""
    reply = _excl_reply("其他包亦适用", ["XA_Alpha", "XA_Beta"])
    plan, expansion = _guarded(EXCL_TEXT, [_item(0, ["XA_Alpha"]), _item(1, ["XA_Beta"])], reply,
                               _parsed(["XA_Alpha"], ["XA_Beta"]), {0: [_row("XA_Alpha")]})
    assert expansion.items[0].block == G.EXPAND_EXCLUDED and not plan.items[0].buildable


def test_c5_upgrade_e1_goes_to_manual_with_own_code():
    """升级权益「XA_Alpha 升到 XA_Plus，其他包也适用，各升一档，XA_Beta 升到 XA_Max」：E1 一律转人工，独立原因码。"""
    text = "政策 1：XA_Alpha 升到 XA_Plus，其他包也适用，各升一档，XA_Beta 升到 XA_Max。政策 2：XA_Beta 升到 XA_Max。"
    parsed = _parsed_rows([("XA_Alpha", "XA_Plus_copy")], [("XA_Beta", "XA_Max_copy")])
    items = [dataclasses.replace(_item(0, ["XA_Alpha"], benefit="升级权益"), values={
        **_item(0, ["XA_Alpha"]).values, "packages": [_row("XA_Alpha", "XA_Plus_copy")]}),
        dataclasses.replace(_item(1, ["XA_Beta"], benefit="升级权益"), values={
            **_item(1, ["XA_Beta"]).values, "packages": [_row("XA_Beta", "XA_Max_copy")]})]
    reply = {"policies": {"0": {"package_scope": _scope("E1", "XA_Alpha 升到 XA_Plus，其他包也适用，各升一档，XA_Beta 升到 XA_Max"),
                                "packages": [{"current_package": "XA_Alpha"}, {"current_package": "XA_Beta"}]}}}
    plan, expansion = _guarded(text, items, reply, parsed, {0: [_row("XA_Alpha"), _row("XA_Beta")]})
    assert expansion.items[0].block == G.EXPAND_NON_GIFT and not expansion.items[0].expect
    assert plan.items[0].reason == G.EXPAND_NON_GIFT
    assert ("packages", G.CODE_NON_GIFT) in plan.items[0].parse_reasons
    assert G.blocked_reasons()["expand_non_gift_type"] == G.EXPAND_NON_GIFT


# ---------------------------------------------------------------- S-1-3（G740）：展开行写历史日期与平台口径，不写包名

def _dated(rows, created="2031-04-15"):
    out = F.HistoryRows(rows)
    out.created, out.scope = created, F.platform_scope(r["current_package"] for r in rows)
    return out


def test_s13_expansion_line_has_history_date_and_scope_without_package_names():
    history = {0: _dated([_row("XA_Alpha"), _row("XA_Beta"), _row("XA_Delta")])}
    _, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(["XA_Alpha", "XA_Beta"]), _parsed(*NAMED), history)
    [line] = [x for x in expansion.items[0].lines if x.startswith("节目包按")]
    assert line == "节目包按本封点名包并集展开：单平台 2 行（同公司 2031-04-15 同类型政策为单平台）"
    assert not any(name in line for name in ("XA_", "XB_", "Alpha", "Beta", "Delta"))


def test_s13_history_basis_line_format():
    history = {0: _dated([_row("XA_Alpha"), _row("XB_Alpha")])}
    _, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(["XA_Alpha", "XB_Alpha"]), _parsed(*NAMED), history)
    assert expansion.items[0].lines[0] == "节目包按同公司 2031-04-15 同类型政策展开：多平台 2 行"


def test_s13_unknown_history_date_written_as_unknown_and_not_blocking():
    history = {0: _dated([_row("XA_Alpha"), _row("XA_Beta")], created=None)}
    plan, expansion = _guarded(E1_TEXT, [_item(0, ["XA_Alpha"])], _e1(["XA_Alpha", "XA_Beta"]), _parsed(*NAMED),
                               history)
    assert expansion.items[0].block is None
    assert "节目包按本封点名包并集展开：单平台 2 行（同公司 未知 同类型政策为单平台）" in expansion.items[0].lines
    done = dataclasses.replace(_item(0, ["XA_Alpha", "XA_Beta"]))
    assert G.guard_plan(Plan((done,)), _parsed(*NAMED), E1_TEXT, expansion).items[0].buildable


def test_s13_expansion_line_survives_report_masking():
    """群汇报对「自动调整」各行先走存档遮盖、再遮号码：日期不被当成号码遮掉。"""
    from qianshu.approval.redact import redact
    from qianshu.feishu.report import LINE_LIMIT, NUMBER_MASK, free_text

    for line in ("节目包按同公司 2031-04-15 同类型政策展开：多平台 12 行",
                 "节目包按本封点名包并集展开：单平台 3 行（同公司 2031-04-15 同类型政策为单平台）"):
        shown = free_text(redact(line), LINE_LIMIT)
        assert shown == line and NUMBER_MASK not in shown
