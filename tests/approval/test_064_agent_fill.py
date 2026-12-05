"""0.6.4（Trace #221，G673 / G676）：模型补全后建单、补不出交人工、补全后门禁照查、F6、四条底线、群汇报附新写部分。
模型调用全部用替身，不连任何真实系统；数据均为合成。"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from approval_fakes import T0
from e2e_fakes import E2E, Spec

from qianshu.approval import fill as FL
from qianshu.approval.ports import Failed, Filled, FillRequest, PlanItem, Unknown
from qianshu.mingdao import flow as F

FUTURE = dict(start="2026-12-20", end="2027-01-20")


class StubFiller:
    """FillPort 替身：记下请求，按 answers 回答（字段 → (值, 依据)）；raise_ 为真时抛异常。"""

    def __init__(self, answers=None, *, result=None, raise_=False):
        self.answers = answers or {}
        self.result = result
        self.raise_ = raise_
        self.requests: list[FillRequest] = []

    def fill(self, request):
        self.requests.append(request)
        if self.raise_:
            raise RuntimeError("合成模型故障")
        if self.result is not None:
            return self.result
        return Filled({k: v for k, v in self.answers.items() if k in request.missing})


@pytest.fixture
def e2e(tmp_path):
    world = E2E(tmp_path)
    world.pipeline.real_validate = True
    yield world
    world.ledger.close()


def _live(e2e, *specs, reply="同意"):
    e2e.application("<a1@example.org>", list(specs))
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", text=reply)
    return e2e.run()


def _no_submit(world):
    assert world.flow.forbidden == []
    assert not any(hasattr(F.Flow, name) for name in ("submit", "withdraw", "approve"))


# ---------------------------------------------------------------- 缺字段 → 模型补全后可建

def test_missing_field_blocked_without_filler(e2e):
    """红：没有补全时，解析侧缺字段照旧不建（0.6.3 行为）。"""
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    assert e2e.flow.count("create") == 0
    assert e2e.messages("字段不全或不确定：gift_days")


def test_missing_field_filled_then_built_with_adjustment(e2e):
    e2e.filler = StubFiller({"gift_days": (3, "同公司同类政策常见送 3 天")})
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    assert e2e.flow.count("create") == 1
    [request] = e2e.filler.requests
    assert request.missing == ("gift_days",) and "合成申请" in request.text
    assert request.fields["recharge_days"] == 30 and "gift_days" not in request.fields
    [built] = e2e.messages("已建单")
    assert "赠送天数：3（依据：同公司同类政策常见送 3 天）" in built
    # 补全调用计入每日解析上限：占用 1 次 + 补全 1 次。
    assert e2e.ledger.parses_on(e2e.clock().date().isoformat()) == 2
    _no_submit(e2e)


def test_fill_basis_quoting_application_is_replaced(e2e):
    e2e.filler = StubFiller({"gift_days": (3, "政策内容：充值 30 天送 3 天")})
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    [built] = e2e.messages("已建单")
    assert "赠送天数：3（依据：" + FL.BASIS_QUOTED + "）" in built
    assert "充值 30 天送 3 天" not in built


# ---------------------------------------------------------------- 补不出 → 交人工

@pytest.mark.parametrize("filler", [
    StubFiller({}),
    StubFiller(result=Failed("模型补全回复不是 JSON")),
    StubFiller(result=Unknown("模型补全调用失败")),
    StubFiller(raise_=True),
])
def test_fill_not_produced_goes_to_human(e2e, filler):
    e2e.filler = filler
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    assert e2e.flow.count("create") == 0
    [message] = e2e.messages("未建单")
    assert "模型补全未补出，交人工" in message


def test_fill_skipped_when_daily_parse_limit_reached(e2e):
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    for _ in range(e2e.settings.daily_parse_limit - 1):
        e2e.ledger.count_parse(e2e.clock())
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    assert e2e.filler.requests == [] and e2e.flow.count("create") == 0
    assert e2e.messages("已达每日解析上限，模型补全未做")


# ---------------------------------------------------------------- 补全后门禁照查（R7、R8、同名）

def test_fill_violating_r7_still_blocked(e2e):
    e2e.filler = StubFiller({"maintain_mutual_exclusion_group": ("否", "合成依据")})
    _live(e2e, Spec("XA_gold", uncertain=("maintain_mutual_exclusion_group",), **FUTURE))
    assert len(e2e.filler.requests) == 1 and e2e.flow.count("create") == 0
    assert e2e.messages("互斥组须为是")


def test_fill_cannot_override_explicit_no_mutex(e2e):
    """原文明确为「否」（候选「否」）时，模型给「是」也不收，仍交人工（R7）。"""
    e2e.filler = StubFiller({"maintain_mutual_exclusion_group": ("是", "合成依据")})
    _live(e2e, Spec("XA_gold", uncertain=("maintain_mutual_exclusion_group",),
                    candidates={"maintain_mutual_exclusion_group": ["否"]}, **FUTURE))
    assert e2e.flow.count("create") == 0
    assert e2e.messages("模型补全未补出，交人工")


def test_fill_violating_r8_still_blocked(e2e):
    e2e.flow.tag_end = "2027-06-30"
    e2e.filler = StubFiller({"end_date": ("2027-12-31", "合成依据")})
    _live(e2e, Spec("XA_gold", uncertain=("end_date",), **FUTURE))
    assert len(e2e.filler.requests) == 1 and e2e.flow.count("create") == 0
    assert e2e.messages(F.R8_TAG_END_EARLIER)


def test_fill_not_attempted_when_platform_has_same_name(e2e):
    """同名查重命中：补了也建不成，不调模型、不建（查重不被补全绕过）。"""
    e2e.flow.platform["existing"] = {"c_name": "XA_gold"}
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    assert e2e.filler.requests == [] and e2e.flow.count("create") == 0


def test_fill_fields_rules():
    def item(**kw):
        base = dict(key="0", name="x", country=None, policy_type=None, benefit_type=None, values={}, buildable=False)
        return PlanItem(**{**base, **kw})

    assert FL.fill_fields(item(parse_reasons=(("gift_days", "uncertain"),))) == ("gift_days",)
    assert FL.fill_fields(item(parse_reasons=(("*", "structure"),))) == ()
    assert FL.fill_fields(item(mingdao_status="blocked", mingdao_reason="降包用户取消优惠须确认具体取值",
                               reason_side="mingdao")) == ("cancel_on_downgrade",)
    assert FL.fill_fields(item(mingdao_status="blocked", mingdao_reason="标签存在 _image 影子版本：需人工选择",
                               reason_side="mingdao")) == ("user_tags",)
    for reason in ("缺标签：需配置人先建", F.R8_TAG_END_UNKNOWN, "平台已有同名记录，未建单"):
        assert FL.fill_fields(item(parse_reasons=(("gift_days", "uncertain"),), mingdao_status="blocked",
                                   mingdao_reason=reason)) == ()
    assert FL.fill_fields(item(buildable=True)) == ()
    assert FL.fill_fields(item(duplicate=True, parse_reasons=(("gift_days", "x"),))) == ()


def test_parse_reply_shapes():
    ok = FL.parse_reply('```json\n{"fields": {"gift_days": {"value": 3, "basis": "b"}}}\n```', ("gift_days",))
    assert ok == Filled({"gift_days": (3, "b")})
    assert isinstance(FL.parse_reply("无法判断", ("gift_days",)), Failed)
    assert isinstance(FL.parse_reply('{"x": 1}', ("gift_days",)), Failed)


def test_model_filler_failure_is_unknown():
    def boom(system, user):
        raise RuntimeError("合成网络错误")

    request = FillRequest("0", "合成申请", {}, ("gift_days",))
    assert isinstance(FL.ModelFiller(boom, "sys").fill(request), Unknown)
    seen = []
    filler = FL.ModelFiller(lambda s, u: seen.append(json.loads(u)) or '{"fields": {}}', "sys")
    assert filler.fill(request) == Filled({})
    assert seen[0]["missing"] == ["gift_days"] and seen[0]["application"] == "合成申请"


# ---------------------------------------------------------------- F6：降包取消按同公司历史

def test_f6_downgrade_from_company_history_without_model(e2e):
    e2e.flow.history = {"cancel_on_downgrade": "否"}
    e2e.filler = StubFiller({})
    _live(e2e, Spec("XA_gold", uncertain=("cancel_on_downgrade",), **FUTURE))
    assert e2e.filler.requests == [] and e2e.flow.count("create") == 1
    [built] = e2e.messages("已建单")
    assert "降包用户取消优惠：否（依据：同公司历史政策取值）" in built


def test_f6_without_history_asks_model(e2e):
    e2e.flow.defaults = {"cancel_on_downgrade": {"default": "是"}}
    e2e.filler = StubFiller({"cancel_on_downgrade": ("是", "清单默认值")})
    _live(e2e, Spec("XA_gold", uncertain=("cancel_on_downgrade",), **FUTURE))
    [request] = e2e.filler.requests
    assert request.defaults == {"cancel_on_downgrade": {"default": "是"}} and request.history == {}
    assert e2e.flow.count("create") == 1


# ---------------------------------------------------------------- 演练档也走补全

def test_drill_counts_filled_items_as_buildable(e2e):
    e2e.mode, e2e.live_since = "dryrun", None
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    e2e.application("<a1@example.org>", [Spec("XA_gold", uncertain=("gift_days",), **FUTURE)])
    e2e.mail.reply("<r1@example.com>", "<a1@example.org>", when=T0 - timedelta(days=3))
    e2e.run()
    [record] = [json.loads(p.read_text()) for p in (e2e.tmp / "drill").glob("*.json") if p.name != "summary.json"]
    [item] = record["items"]
    assert item["buildable"] is True and "赠送天数：3（依据：合成依据）" in item["adjustments"]
    summary = json.loads((e2e.tmp / "drill" / "summary.json").read_text())
    assert summary["totals"]["buildable"] == 1 == summary["totals"]["buildable_test"]
    assert e2e.flow.count("create") == 0   # 演练写入为 0


# ---------------------------------------------------------------- 四条底线（补全后同样成立）

def test_floor_no_submit_and_live_never_deletes(e2e):
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    _no_submit(e2e)
    assert e2e.flow.count("delete") == 0


def test_floor_result_unknown_not_resent(e2e):
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    e2e.flow.create_result = F.Unknown("合成：结果未知")
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    e2e.run(times=2)
    assert e2e.flow.count("create") == 1


def test_floor_readback_mismatch_stops_writes(e2e):
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    e2e.flow.corrupt = {"c_name"}
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE),
          Spec("XB_gold", uncertain=("gift_days",), **FUTURE))
    assert e2e.flow.count("create") == 1 and e2e.ledger.stop_active() is not None
    assert e2e.messages("已停写")


def test_floor_test_mode_deletes_only_ledger_test_order(e2e):
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    deletes = [c for c in e2e.flow.calls if c[0] == "delete"]
    sends = e2e.ledger.sends()
    assert deletes == []                                         # 0.7.0（G699）：测试单人工删除，主路不调用删除
    assert all(row["test"] for row in sends)


# ---------------------------------------------------------------- 群汇报附新写部分（产品文档 6.1、6.5）

def test_report_appends_authored_after_approved_line(e2e):
    # 本分支基线的判定仍是白名单（关键词判定在另一分支，judge.py 不在本卡范围）：用两边都判同意的写法。
    e2e.filler = StubFiller({"gift_days": (3, "合成依据")})
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE), reply="同意，谢谢！")
    [built] = e2e.messages("已建单")
    assert "邮件审批：已判同意\n回复新写部分：同意，谢谢！" in built


def test_report_unbuilt_also_appends_authored(e2e):
    _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE), reply="同意。")
    [message] = e2e.messages("未建单")
    assert "邮件审批：已判同意\n回复新写部分：同意。" in message


def test_report_authored_masks_address_and_passes_outlet_guard(e2e):
    from e2e_fakes import COOKIE
    from qianshu.approval.adapters import ReportAdapter
    from qianshu.approval.ports import Built, NotBuilt

    adapter = ReportAdapter(e2e.reporter, lambda rid: f"https://md.example.invalid/row/{rid}", "live")
    adapter.report(Built("<a1@example.org>", "XA_gold", "rec-1", False, "同意，请合成同事协助 helper@example.org"))
    [built] = e2e.sent
    assert "邮件审批：已判同意\n回复新写部分：同意，请合成同事协助 [邮箱已遮盖]" in built
    assert "helper@example.org" not in built
    # 新写部分夹带登记的敏感值时，经 Reporter 遮盖与出口比对，不会原样外发。
    adapter.report(NotBuilt("<r1@example.com>", "<a1@example.org>", (("XA_gold", "合成原因"),), "同意 " + COOKIE))
    assert all(COOKIE not in text for text in e2e.sent)


# ---------------------------------------------------------------- G684：模型报结构问题不再整封拦下

def test_g684_structure_issues_do_not_block_test_mode(e2e):
    e2e.pipeline.structure_codes = ("main_overlap", "main_overlap", "unanchored")
    e2e.mode, e2e.targets, e2e.live_since = "test", ("<r1@example.com>",), None
    _live(e2e, Spec("XA_gold"))
    assert e2e.flow.count("create") == 1 and not e2e.messages("需人工核对全文")
    [built] = [m for m in e2e.sent if "测试单" in m and "测试单请人工删除" in m]
    assert not built.startswith("<at")      # 提示附在条目上，不额外 @
    assert "解析提示：结构存疑（码 main_overlap×2、unanchored×1），请人工提交前核对" in built


def test_g684_structure_issues_live_still_validated_and_hinted(e2e):
    e2e.pipeline.structure_codes = ("unanchored",)
    _live(e2e, Spec("XA_gold", **FUTURE))
    assert e2e.flow.count("create") == 1
    [built] = e2e.messages("已建单")
    assert "解析提示：结构存疑（码 unanchored×1）" in built


def test_g684_no_policies_still_reports_none_parsed(e2e):
    e2e.pipeline.structure_codes = ("unanchored",)
    _live(e2e)  # 替身模型报结构问题，但一条政策都没解析出
    assert e2e.flow.count("create") == 0 and e2e.messages("没有解析出政策")


def test_g684_not_built_logged_with_code_and_recorded(e2e, caplog):
    with caplog.at_level("WARNING"):
        _live(e2e, Spec("XA_gold", uncertain=("gift_days",), **FUTURE))
    assert "approval_not_built code=needs_applicant:" in caplog.text   # 0.7.0：字段不全归「需申请人补充」
    assert "gift_days" not in "".join(r.getMessage() for r in caplog.records if "approval_not_built" in r.getMessage())
    [row] = e2e.ledger.not_built_log()
    assert row["item"] == "XA_gold" and "gift_days" in row["reason"] and row["code"].startswith("needs_applicant:")
