"""0.7.0（Trace #251，G714）：同公司缺同类型「配置完成」历史政策时，借同国他公司同类型最近一条的人员 / 通知字段。

合成服务端与合成数据，不连真实明道云。公司表 COUNTRY_ID 相同、中文名都以本封查找值开头的他公司才算同国。
"""
import json
from copy import deepcopy

import pytest

from qianshu.approval.ports import NEEDS_CONFIGURER, reason_category
from qianshu.mingdao import create_order as O
from qianshu.mingdao import flow as F
from test_flow import COMPANY_A, COMPANY_COLS, COMPANY_ID, CREATED, H1, OLD_CUR, env, only  # noqa: F401

SIBLING = "aaaaaaaa-1111-4aaa-8aaa-aaaaaaaaaaaa"          # 同国他公司（公司表行）
S1 = "bbbbbbbb-1111-4bbb-8bbb-bbbbbbbbbbbb"               # 他公司同类型「配置完成」较早一条
S2 = "bbbbbbbb-2222-4bbb-8bbb-bbbbbbbbbbbb"               # 他公司同类型「配置完成」最新一条
SIBLING_NAME = COMPANY_A + " 分部"                        # 他公司中文名（以本封查找值开头）
PEOPLE = {"c_approver": "审批人", "c_configurer": "配置人", "c_notice": "通知发送人群",
          "c_notice_err": "通知发送人群-错误"}
EXTRA = {**{c: {"label": label, "type": 26} for c, label in PEOPLE.items()},
         "c_use": {"label": "公司名称-使用", "type": 2}}


def member(account, name):
    return [{"accountId": account, "fullname": name}]


@pytest.fixture
def fb(env):
    """表单换成真实结构：照抄字段只有 4 个人员 / 通知字段与「公司名称-使用」；本公司没有同类型「配置完成」政策。"""
    cfg, server, web = env.config, env.server, env.web
    for control in ("c_note", "c_generated"):
        del cfg["fields"][control]
    cfg["fields"].update(deepcopy(EXTRA))
    cfg["flow"]["workflow_filled"] = []
    cfg["flow"]["web"]["company"] = {**cfg["flow"]["web"]["company"],
                                     "columns": {**COMPANY_COLS, "name_en": "f_name_en"}}
    server.extra_fields = deepcopy(EXTRA)
    web.tables["company"][0]["f_name_en"] = "合成公司"
    web.tables["company"].append({"rowid": SIBLING, "f_name_cn": SIBLING_NAME, "f_code": "AB", "f_id": "202",
                                  "f_country": "C1", "f_name_en": "合成分部"})
    for row in server.history:
        row.update({c: member("acc_own_" + c, "本公司" + label) for c, label in PEOPLE.items()},
                   c_use="合成公司")
    # 本公司同类型（定向 × 赠送时长）那条还是「新建」：不算来源；升级权益那条「配置完成」，节目包仍从它找。
    server.history[0]["c_status"] = [{"key": "st_new", "value": "新建"}]

    def sibling(row_id, created):
        row = deepcopy(server.history[0])
        row.update({"rowId": row_id, "_createdAt": created, "_updatedAt": created, "c_name": "他公司政策" + row_id[:4],
                    "c_company_lookup": SIBLING_NAME, "c_company": [{"sid": SIBLING, "name": "合成分部"}],
                    "c_company_id": "202", "c_status": [{"key": "st_done", "value": "配置完成"}],
                    "c_use": "合成分部", "c_tags": 0,
                    **{c: member("acc_sib_" + row_id[:4] + c, "他公司" + label + row_id[:4])
                       for c, label in PEOPLE.items()}})
        return row
    server.history += [sibling(S1, "2026-11-01 10:00:00"), sibling(S2, "2026-11-20 10:00:00")]
    server.tags.update({S1: [], S2: []})
    return env


def plan(env, mode="正式"):
    return only(env.make().plan(env.export(), mode, COMPANY_A))


def cells(item):
    return {c["controlId"]: c["value"] for c in item.controls}


def accounts(cell):
    return [entry["accountId"] for entry in json.loads(cell)]


def test_fallback_borrows_four_people_fields_from_latest_same_country_policy(fb):
    result = plan(fb)
    assert isinstance(result, F.Buildable), result
    item = result.item
    written = cells(item)
    for control, label in PEOPLE.items():
        assert accounts(written[control]) == ["acc_sib_bbbb" + control]          # 取 S2（创建时间最新）
        assert f"{label}：他公司{label}bbbb（依据：同国他公司同类型政策）" in item.adjustments
    assert written["c_use"] == "合成公司"                                          # 取本公司公司表，不照抄来源
    assert "公司名称-使用：合成公司（依据：本公司公司表）" in item.adjustments
    assert F.FALLBACK_WARNING in item.adjustments
    assert f"照抄来源：同国他公司「{SIBLING_NAME}」同类型最近一条配置完成政策" in item.adjustments
    # 公司、公司ID、节目包仍按本公司现查：节目包取本公司升级权益那条历史的包（OLD_CUR），不取他公司。
    assert json.loads(written["c_company"]) == [{"sid": COMPANY_ID}]
    assert written["c_company_id"] == "101"
    assert json.loads(written["c_pkgs"])[0][0] == {"controlId": "k_cur", "value": O.compact([{"sid": OLD_CUR}])}
    assert fb.server.counts["write"] == 0
    assert ("GET", f"/v3/app/worksheets/ws_policy/rows/{S2}") in fb.server.requests


def test_fallback_item_creates_and_reads_back(fb):
    flow = fb.make()
    item = only(flow.plan(fb.export(), "正式", COMPANY_A)).item
    bound = flow.bind_approval(item, "https://feishu.cn/docx/Synthetic1")
    assert isinstance(flow.create(bound), F.Created)
    assert fb.server.counts["create"] == 1
    assert isinstance(flow.readback(CREATED, bound), F.Match)


def test_own_same_type_history_wins_no_fallback(fb):
    fb.server.history[0]["c_status"] = [{"key": "st_done", "value": "配置完成"}]
    item = plan(fb).item
    written = cells(item)
    assert accounts(written["c_approver"]) == ["acc_own_c_approver"]
    assert F.FALLBACK_WARNING not in item.adjustments
    assert not any("同国他公司" in note for note in item.adjustments)


def test_fallback_tie_takes_latest_by_rowid(fb):
    fb.server.history[-2]["_createdAt"] = fb.server.history[-1]["_createdAt"]
    item = plan(fb).item
    assert accounts(cells(item)["c_approver"]) == ["acc_sib_bbbbc_approver"]   # S2 rowId 较大
    assert "历史政策多条并列，取最新一条为照抄来源" in item.adjustments


@pytest.mark.parametrize("change", ["other_country", "name_not_prefixed", "no_same_type", "not_done", "only_self"])
def test_no_reliable_same_country_source_keeps_old_reason(fb, change):
    sibling = fb.web.tables["company"][1]
    if change == "other_country":
        sibling["f_country"] = "C2"
    elif change == "name_not_prefixed":
        # 同 COUNTRY_ID 但中文名不以本封查找值开头（如总部类主体、已删除主体）：映射不可靠，不作来源。
        sibling["f_name_cn"] = "其他主体"
        for row in fb.server.history[-2:]:
            row["c_company_lookup"] = "其他主体"
    elif change == "no_same_type":
        for row in fb.server.history[-2:]:
            row["c_benefit_type"] = [{"key": "k2", "value": "升级权益"}]
            row["c_policy_type"] = [{"key": "k1", "value": "公开政策"}]
    elif change == "not_done":
        for row in fb.server.history[-2:]:
            row["c_status"] = [{"key": "st_cfg", "value": "待配置"}]
    elif change == "only_self":
        del fb.web.tables["company"][1]
    result = plan(fb)
    assert isinstance(result, F.Skip) and result.reason == "本公司缺该类型历史政策"
    assert fb.server.counts["write"] == 0


def test_fallback_without_company_table_name_goes_to_manual(fb):
    del fb.config["flow"]["web"]["company"]["columns"]["name_en"]
    result = plan(fb)
    assert isinstance(result, F.Skip) and result.reason == F.FALLBACK_OWN_NAME_MISSING
    assert reason_category(result.reason) == NEEDS_CONFIGURER


def test_fallback_never_borrows_other_template_fields(fb):
    fb.config["fields"]["c_note"] = {"label": "模板备注", "type": 2}
    result = plan(fb)
    assert isinstance(result, F.Skip)
    assert result.reason == "本公司缺该类型历史政策（同国他公司兜底不借字段「模板备注」）"
    assert reason_category(result.reason) == NEEDS_CONFIGURER


def test_fallback_still_needs_own_packages(fb):
    # 节目包仍只从本公司历史政策找：本公司唯一一条「配置完成」政策没有节目包时，借了人员字段也不建。
    fb.server.history[1]["c_pkgs"] = 0
    result = plan(fb)
    assert isinstance(result, F.Skip) and result.reason.startswith("本条缺节目包")
