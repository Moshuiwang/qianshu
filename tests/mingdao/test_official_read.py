"""0.10.0：公司、标签、资费三张表改走官方接口只读（official_read），不需网页登录。"""

import json

import httpx
import pytest

from qianshu.mingdao import flow as F
from qianshu.mingdao import official_read as R
from qianshu.mingdao import web_read as W
from test_flow import (COMPANY_A, COMPANY_ID, OTHER_COMPANY, TAG_ID, TARIFF_ID, TOKEN, WEB_TABLES,  # noqa: F401
                       env, only, tariff_env)


class Official:
    """合成官方 v3 接口：GET 表结构、POST rows/list（useFieldIdAsKey，行号键 rowid，total 总数）。"""

    def __init__(self, tables):
        self.tables = tables          # 与网页替身共用同一份行数据
        self.calls = []
        self.bodies = []
        self.total_bias = 0
        self.fail = None              # None / "http" / "success_false"

    def handler(self, request):
        path = request.url.path
        self.calls.append((request.method, path, request.headers["HAP-Appid"]))
        assert request.url.host == "api.mingdao.com"
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        if self.fail == "http":
            return httpx.Response(500, json={"success": False})
        if self.fail == "success_false":
            return httpx.Response(200, json={"success": False, "error_code": 50013})
        table = next(k for k, v in WEB_TABLES.items() if f"/v3/app/worksheets/{v['worksheet_id']}" in path)
        assert request.headers["HAP-Appid"] == WEB_TABLES[table]["app_id"]   # 表所属应用，不是政策应用
        if request.method == "GET":
            return httpx.Response(200, json={"success": True, "error_code": 1, "data": {"fields": []}})
        body = json.loads(request.content)
        self.bodies.append(body)
        assert body["useFieldIdAsKey"] is True and body["viewId"] == WEB_TABLES[table]["view_id"]
        conditions = body.get("filter", {}).get("children", [])
        rows = [r for r in self.tables[table]
                if all(str(r.get(c["field"])) in c["value"] and c["operator"] == "eq" for c in conditions)]
        size, page = body["pageSize"], body["pageIndex"]
        return httpx.Response(200, json={"success": True, "error_code": 1, "data": {
            "rows": rows[(page - 1) * size: page * size], "total": len(rows) + self.total_bias}})


@pytest.fixture
def official(env):
    return Official(env.web.tables)


def reader(official, **kwargs):
    return R.OfficialTableReader(WEB_TABLES, TOKEN, transport=httpx.MockTransport(official.handler), **kwargs)


def test_refuses_unknown_table_and_keyword_without_sending(official):
    r = reader(official)
    with pytest.raises(W.Refused, match="表不在只读授权内"):
        r.rows("policy")
    with pytest.raises(W.Refused, match="不支持关键词"):
        r.rows("tag", "合成标签")
    with pytest.raises(W.Refused, match="不在只读授权内"):
        r._send("tag", "DELETE")
    with pytest.raises(W.Refused, match="不在只读授权内"):
        r._send("tag", "POST", "/rows")
    assert official.calls == [] and r.sent == 0


def test_rows_use_table_app_and_exact_filter(official):
    rows = reader(official).rows("tag", "", equals=("f_tag_name", "合成标签", 2))
    assert [row["rowid"] for row in rows] == [TAG_ID]
    assert official.bodies[0]["filter"] == {"type": "group", "logic": "AND", "children": [
        {"type": "condition", "field": "f_tag_name", "operator": "eq", "value": ["合成标签"]}]}
    assert {app for _, _, app in official.calls} == {"app_other"}


def test_pages_until_total(official):
    rows = reader(official, page_size=1).rows("tariff")
    assert len(rows) == 2 and [b["pageIndex"] for b in official.bodies] == [1, 2]


@pytest.mark.parametrize("fail", ["http", "success_false"])
def test_unconfirmed_response_is_incomplete(official, fail):
    official.fail = fail
    with pytest.raises(W.Incomplete):
        reader(official).rows("tag")


def test_total_mismatch_is_incomplete(official):
    official.total_bias = 1
    with pytest.raises(W.Incomplete, match="条数与总数不符"):
        reader(official).rows("tag")


def test_duplicate_rowid_is_incomplete(official, env):
    env.web.tables["tag"].append(dict(env.web.tables["tag"][0]))
    with pytest.raises(W.Incomplete, match="条数与总数不符"):
        reader(official).rows("tag")


def test_plan_with_official_reader_matches_web(env, official):
    """把网页只读客户端换成官方只读客户端，判定结果与写入值不变，且不发任何网页请求。"""
    via_web = only(env.make().plan(env.export(), "正式", COMPANY_A))
    env.web.calls.clear()
    via_official = only(env.make(web=reader(official)).plan(env.export(), "正式", COMPANY_A))
    assert isinstance(via_official, F.Buildable), via_official
    assert via_official.item.controls == via_web.item.controls
    cells = {c["controlId"]: c["value"] for c in via_official.item.controls}
    assert json.loads(cells["c_company"]) == [{"sid": COMPANY_ID}] and json.loads(cells["c_tags"]) == [{"sid": TAG_ID}]
    assert env.web.calls == [] and official.calls


def test_tariff_with_official_reader(tariff_env):
    official = Official(tariff_env.web.tables)
    result = only(tariff_env.make(web=reader(official)).plan(tariff_env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert json.loads({c["controlId"]: c["value"] for c in result.item.controls}["c_tariff"]) == [{"sid": TARIFF_ID}]


def test_ready_checks_login_with_probe_not_official_reader(env, official):
    """建单仍用网页会话：登录检查走 login_probe；官方只读本身可用不代表登录有效。"""
    env.web.valid = set()
    flow = env.make(web=reader(official), login_probe=env.web.reader())
    assert flow.ready() is False and env.web.relogins == 1
    env.web.valid = {env.web.token()}
    assert flow.ready() is True
    assert env.make(web=reader(official)).ready() is True   # 不给 login_probe：官方只读不会登录失效
