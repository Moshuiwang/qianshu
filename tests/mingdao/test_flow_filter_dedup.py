"""080（Trace #259 S-1-3）：公司、同公司查重与同标签查重改用官方接口关联筛选直接查，不再逐行读关联。

合成服务端按真实接口实测口径模拟筛选（公司关联 eq sid、标签关联 in [sid…]）；不连真实明道云。
"""
import pytest

from qianshu.mingdao import create_order as O
from qianshu.mingdao import flow as F
from test_flow import COMPANY_A, COMPANY_ID, H1, H2, OTHER_COMPANY, TAG_ID, env, only  # noqa: F401（env 为 fixture）
from test_flow_same_tag_views import DEDUP_VIEWS, NEW_ROW, PENDING_ROW, add_policy, views  # noqa: F401


def plan(env, mode="正式"):  # noqa: F811
    return only(env.make().plan(env.export(), mode, COMPANY_A))


def relation_reads(env, control):  # noqa: F811
    return [path for _, path in env.server.requests if path.endswith("/relations/" + control)]


def condition(field, operator, value):
    return {"type": "condition", "field": field, "operator": operator, "value": value}


NAME = condition("c_company_lookup", "eq", COMPANY_A)
COMPANY = condition("c_company", "eq", COMPANY_ID)
TAG = condition("c_tags", "in", [TAG_ID])


def test_filters_shape_and_no_relation_reads(views):
    """公司与查重各视图按「公司名称」eq + 公司关联 eq 公司行 ID 筛选；同标签再叠加标签关联 in 本条标签。
    公司、标签关联一次都不逐行读。"""
    views.server.list_company_null = True        # 真实列表接口：公司关联控件为 null
    add_policy(views, NEW_ROW, "新建")
    result = plan(views)
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG
    assert [hit[0] for hit in result.existing] == [NEW_ROW]
    filters = views.server.filters
    assert filters and all(f[:2] == [NAME, COMPANY] for f in filters)
    assert {len(f) for f in filters} == {2, 3}
    assert all(f[2] == TAG for f in filters if len(f) == 3)
    assert sorted(views.server.list_views) == sorted(["view_hist", *DEDUP_VIEWS])
    assert sorted(views.server.tag_list_views) == sorted(["view_hist", *DEDUP_VIEWS])
    assert relation_reads(views, "c_company") == [] and relation_reads(views, "c_tags") == []
    assert views.server.counts["write"] == 0


@pytest.mark.parametrize(("status", "row_id"), [("新建", NEW_ROW), ("待审批", PENDING_ROW)])
def test_unfinished_hit_with_null_company_cell(views, status, row_id):
    """列表里公司关联为 null（真实形态）时，「新建」「待审批」同标签命中仍成立（070 E-1 口径）。"""
    views.server.list_company_null = True
    add_policy(views, row_id, status)
    result = plan(views)
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG
    assert [hit[0] for hit in result.existing] == [row_id]


def test_other_company_unfinished_not_hit_with_null_cell(views):
    views.server.list_company_null = True
    add_policy(views, NEW_ROW, "新建", company=OTHER_COMPANY)
    assert isinstance(plan(views), F.Buildable)


def test_multi_tag_any_hit(views):
    """多标签：任一标签命中即算（标签关联 in 全部本条标签）。"""
    other = "cdcdcdcd-cdcd-4cdc-8cdc-cdcdcdcdcdcd"
    add_policy(views, NEW_ROW, "新建", tag=other)
    context = F.CompanyContext(COMPANY_A, COMPANY_ID, "101", (), (), COMPANY_A, "c_company")
    with views.make()._client() as client:
        lookup = F.Lookup(views.make()._api(client), views.config)
        hits = lookup.same_tag(context, "c_tags", [TAG_ID, other], "c_start", "c_end")
    assert [hit[0] for hit in hits] == [NEW_ROW]
    tag_filters = [f[2] for f in views.server.filters if len(f) == 3]
    assert tag_filters and all(f["operator"] == "in" and sorted(f["value"]) == sorted([TAG_ID, other])
                               for f in tag_filters)


@pytest.mark.parametrize("mode", ["正式", "演练"])
def test_tag_filter_read_failure_unconfirmed(views, mode):
    """带标签筛选的读取失败：判「同标签查重未确认」，不当作 0 命中放行。"""
    views.server.fail_filters = {"c_tags"}
    result = plan(views, mode)
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG_UNCONFIRMED


@pytest.mark.parametrize("fault", ["no_signal", "short"])
def test_tag_filter_incomplete_pages_unconfirmed(views, fault):
    """带标签筛选的读取分页不全（没有分页信号、声称还有却读不到）：判未确认。"""
    add_policy(views, NEW_ROW, "新建")
    views.server.page_fault = {"c_tags": fault}
    result = plan(views)
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG_UNCONFIRMED


@pytest.mark.parametrize("cell", [0, "", []])
def test_tag_filter_hit_with_empty_tag_cell_unconfirmed(views, cell):
    """筛选说命中、单元格却明确没有标签：结果与筛选矛盾，判未确认。"""
    add_policy(views, NEW_ROW, "新建")
    views.server.list_override = {"c_tags": cell}
    result = plan(views)
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG_UNCONFIRMED


def test_dedup_view_read_failure_unconfirmed(views):
    """查重视图按公司筛选读失败：判未确认（history 视图照常读到）。"""
    views.server.fail_views = {"view_pending"}
    result = plan(views)
    assert isinstance(result, F.Skip) and result.reason == F.SAME_TAG_UNCONFIRMED


def test_company_filter_read_failure_not_built(env):  # noqa: F811
    """公司筛选读取失败：不建（照旧按历史政策查询未完成停下）。"""
    env.server.fail_filters = {"c_company"}
    result = plan(env)
    assert isinstance(result, F.Skip) and result.reason == "历史政策查询分页不完整"


def test_company_filter_returns_other_company_not_built(env):  # noqa: F811
    """按本公司筛选却回来别家的公司关联：与筛选矛盾，不建。"""
    env.server.list_override = {"c_company": [{"sid": OTHER_COMPANY, "name": "别家"}]}
    result = plan(env)
    assert isinstance(result, F.Skip) and result.reason == "历史政策公司关联读取未确认"


def test_empty_tag_set_sends_no_query(env):  # noqa: F811
    """本条没有标签：直接返回空，不发 in []。"""
    context = F.CompanyContext(COMPANY_A, COMPANY_ID, "101", (), (), COMPANY_A, "c_company")
    with env.make()._client() as client:
        lookup = F.Lookup(env.make()._api(client), env.config)
        assert lookup.same_tag(context, "c_tags", [], "c_start", "c_end") == []
    assert env.server.requests == []


SID = "44444444-4444-4444-8444-444444444444"


@pytest.mark.parametrize(("cell", "own"), [
    (None, True), (1, True), ([{"sid": SID}], True), ('[{"sid": "%s"}]' % SID.upper(), True),
    (2, False), ([{"sid": SID}, {"sid": OTHER_COMPANY}], False),
])
def test_own_cell_check(cell, own):
    """返回行的公司关联单元格：null（列表不带）信筛选；恰为本公司为是；多家为否（原「恰为本公司」口径）。"""
    assert F._own({"rowId": H1, "c_company": cell}, "c_company", SID, "原因") is own


@pytest.mark.parametrize("cell", [0, "", [], [{"sid": OTHER_COMPANY}], "坏值", [{"name": "缺 sid"}]])
def test_own_cell_contradiction(cell):
    with pytest.raises(F.Missing, match="原因"):
        F._own({"rowId": H1, "c_company": cell}, "c_company", SID, "原因")


def test_own_requires_row_id():
    with pytest.raises(F.Missing):
        F._own({"c_company": None}, "c_company", SID, "原因")


def test_history_rows_and_same_tag_unchanged(env):  # noqa: F811
    """照抄来源、节目包复用口径不变：H1（配置完成，最新）作来源；H1 关联同一标签时命中 H1。"""
    env.server.list_company_null = True
    item = plan(env).item
    assert {c["controlId"]: c["value"] for c in item.controls}["c_note"] == "模板备注值-1111"
    env.server.tags[H1] = [{"rowId": TAG_ID, "k_tagname": "合成标签"}]
    result = plan(env)
    assert isinstance(result, F.Skip) and [hit[0] for hit in result.existing] == [H1]
    assert H2 not in [hit[0] for hit in result.existing]


def test_query_rejects_empty_conditions(env):  # noqa: F811
    with env.make()._client() as client:
        lookup = F.Lookup(env.make()._api(client), env.config)
        with pytest.raises(O.Stop):
            lookup._query("view_all", [])
