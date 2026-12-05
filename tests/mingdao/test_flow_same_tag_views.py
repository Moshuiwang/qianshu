"""0.7.0（Trace #251 S-1-1）：同标签查重按 official.search.view_ids 各视图读同公司政策，看得到「新建」「待审批」。

合成服务端按视图只回登记状态的记录：history 视图只含「配置完成」，另有按状态筛选的查重视图；不连真实明道云。
"""
from copy import deepcopy

import pytest

from qianshu.mingdao import flow as F
from test_flow import COMPANY_A, add_named_draft, H1, OTHER_COMPANY, TAG_ID, built, env, only  # noqa: F401（env 为 fixture）

NEW_ROW = "a1a1a1a1-a1a1-4a1a-8a1a-a1a1a1a1a1a1"
PENDING_ROW = "b2b2b2b2-b2b2-4b2b-8b2b-b2b2b2b2b2b2"
STATUS = {"新建": "st_new", "待审批": "st_pending"}
DEDUP_VIEWS = ["view_done", "view_new", "view_pending"]


@pytest.fixture
def views(env):  # noqa: F811
    """history 视图只回「配置完成」；查重视图三个，分别回配置完成、新建、待审批。"""
    env.config["flow"]["history"]["view"] = "view_hist"
    env.config["official"]["search"]["view_ids"] = list(DEDUP_VIEWS)
    env.server.view_status = {"view_hist": {"st_done"}, "view_done": {"st_done"},
                              "view_new": {"st_new"}, "view_pending": {"st_pending"}}
    return env


def add_policy(env, row_id, status, *, tag=TAG_ID, company=None):  # noqa: F811
    """同公司（按公司名称筛选值相同）追加一条未终结状态的政策，关联给定标签。"""
    row = deepcopy(env.server.history[0])
    row.update(rowId=row_id, c_name="合成未终结政策" + row_id[:4],
               c_status=[{"key": STATUS[status], "value": status}], c_note="模板备注值-" + row_id[:4])
    if company is not None:
        row["c_company"] = [{"sid": company, "name": "别的合成公司"}]
    env.server.history.append(row)
    env.server.tags[row_id] = [{"rowId": tag, "k_tagname": "合成标签"}]
    return row


@pytest.mark.parametrize(("status", "row_id"), [("新建", NEW_ROW), ("待审批", PENDING_ROW)])
def test_unfinished_same_tag_blocks_formal(views, status, row_id):
    """同公司「新建」「待审批」政策关联同一标签：正式档拦下，带回该记录。"""
    add_policy(views, row_id, status)
    result = only(views.make().plan(views.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG
    assert [hit[0] for hit in result.existing] == [row_id]
    assert views.server.counts["write"] == 0


@pytest.mark.parametrize("mode", ["演练", "测试"])
def test_unfinished_same_tag_not_blocking_drill_and_test(views, mode):
    """演练、测试档行为不变：命中只带回，不拦；照抄来源仍取「配置完成」那条。"""
    add_policy(views, NEW_ROW, "新建")
    result = only(views.make().plan(views.export(), mode, COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert [hit[0] for hit in result.existing_same_tag] == [NEW_ROW]
    cells = {c["controlId"]: c["value"] for c in result.item.controls}
    assert cells["c_note"] == "模板备注值-1111"


def test_unfinished_row_of_other_company_not_hit(views):
    """公司名称筛选值相同但公司关联是别家：不算本公司，不拦。"""
    add_policy(views, NEW_ROW, "新建", company=OTHER_COMPANY)
    assert isinstance(only(views.make().plan(views.export(), "正式", COMPANY_A)), F.Buildable)


def test_unfinished_row_with_other_tag_not_hit(views):
    add_policy(views, NEW_ROW, "新建", tag="cdcdcdcd-cdcd-4cdc-8cdc-cdcdcdcdcdcd")
    assert isinstance(only(views.make().plan(views.export(), "正式", COMPANY_A)), F.Buildable)


@pytest.mark.parametrize("mode", ["正式", "演练"])
def test_view_read_failure_unconfirmed(views, mode):
    """任一查重视图读失败：判「同标签查重未确认，未建单」。"""
    views.server.fail_views = {"view_pending"}
    result = only(views.make().plan(views.export(), mode, COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG_UNCONFIRMED


def test_dedup_views_read_once_per_company(views):
    """同一次 plan 内同公司两条：每个查重视图只读一次（按公司缓存）。"""
    export = add_named_draft(views.export(), "p2", "合成政策乙", 1)
    results = views.make().plan(export, "演练", COMPANY_A)
    assert len(results) == 2 and all(isinstance(r, F.Buildable) for r in results), results
    assert sorted(views.server.list_views) == sorted(["view_hist", *DEDUP_VIEWS])


def test_history_hit_still_blocks(views):
    """history 视图里的「配置完成」政策关联同一标签：照旧拦下（并集不丢原有记录）。"""
    views.server.tags[H1] = [{"rowId": TAG_ID, "k_tagname": "合成标签"}]
    result = only(views.make().plan(views.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and [hit[0] for hit in result.existing] == [H1]


def test_built_without_unfinished_rows(views):
    assert built(views).name == "合成政策甲"
