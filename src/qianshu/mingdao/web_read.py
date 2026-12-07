"""明道云网页会话只读客户端（Trace #221 S-1-2，S-0-6 实测接口）。

只放行两个读接口，且只允许私有配置登记的三张表（公司、标签、资费）；其余接口或表一律拒绝、不发请求。
分页：响应带 `count` 总数、没有续页标志；按 pageIndex 翻页，末页不足一页即停，读到的条数须等于 `count`。
登录失效（401「帐号已退出」）时调用注入的重登函数一次（F4.4），仍失效即抛 `LoginExpired`，由调用方本批不建。
"""

import httpx

from qianshu.mingdao import create_order as O

HOST = "https://www.mingdao.com"
INFO = "/api/Worksheet/GetWorksheetInfo"
ROWS = "/api/Worksheet/GetFilterRows"
ALLOWED = frozenset({INFO, ROWS})
TABLES = ("company", "tag", "tariff")
PAGE_SIZE = 200
PAGE_LIMIT = 100
CACHE_KEYS = frozenset({"cache_dir", "cache_ttl_hours"})


class Refused(O.Stop):
    """接口或表不在只读授权内，未发请求。"""


class Incomplete(O.Stop):
    """读不完整（条数与 count 不符、超过页数上限、响应未确认）。"""


class LoginExpired(O.Stop):
    """网页会话失效，重登一次后仍失效。"""


class WebReader:
    def __init__(self, tables, token, *, relogin=None, transport=None, page_size=PAGE_SIZE):
        """`tables`：{"company"|"tag"|"tariff": {"worksheet_id", "app_id", "view_id"}}；
        `token()` 返回当前 md_pss_id；`relogin()` 重新登录并保存状态（F4.4），之后再调 `token()` 取新值。"""
        O.require(isinstance(tables, dict) and set(tables) <= set(TABLES) and all(
            isinstance(spec, dict) and all(O.receipt(spec.get(k)) for k in ("worksheet_id", "app_id", "view_id"))
            for spec in tables.values()), "网页只读表配置无效")
        self.tables = tables
        self.allowed = frozenset(spec["worksheet_id"] for spec in tables.values())
        self.token = token
        self.relogin = relogin
        self.relogged = False
        self.page_size = page_size
        options = {} if transport is None else {"transport": transport}
        self.client = httpx.Client(timeout=httpx.Timeout(O._READ_TIMEOUT, connect=O._CONNECT_TIMEOUT),
                                   follow_redirects=False, trust_env=False, **options)
        self.sent = 0

    def close(self):
        self.client.close()

    def post(self, path, body):
        if path not in ALLOWED:
            raise Refused("网页接口不在只读授权内")
        if not isinstance(body, dict) or body.get("worksheetId") not in self.allowed:
            raise Refused("表不在只读授权内")
        for attempt in (0, 1):
            token = self.token()
            O.require(O.secret_safe(token), "网页登录会话无法核实", LoginExpired)
            self.sent += 1
            # #276：服务端 Set-Cookie 下发的会话会被存进客户端 cookie 罐，且服务端优先认 cookie；
            # 每次请求前清空，保证只带现读的会话，重登后的新会话才能生效。
            self.client.cookies.clear()
            try:
                response = self.client.post(HOST + path, json=body, headers={
                    "Authorization": "md_pss_id " + token, "Content-Type": "application/json",
                    "X-Requested-With": "XMLHttpRequest"})
            except httpx.HTTPError:
                raise Incomplete("网页只读请求未确认") from None
            if response.status_code == 401:
                if attempt == 0 and self.relogin is not None and not self.relogged:
                    self.relogged = True
                    try:
                        self.relogin()
                    except Exception:
                        raise LoginExpired("明道云网页登录失效，重新登录失败") from None
                    continue
                raise LoginExpired("明道云网页登录失效，重新登录后仍失效")
            try:
                payload = O.decode(response.content)
            except Exception:
                raise Incomplete("网页只读响应未确认") from None
            if not (200 <= response.status_code < 300 and isinstance(payload, dict) and payload.get("state") == 1):
                raise Incomplete("网页只读响应未确认")
            # 用（可能刷新后的）会话读成功：下次失效时可再重登一次。重登失败或重登后仍 401 则保持已用，不做第二次。
            self.relogged = False
            return payload.get("data")
        raise LoginExpired("明道云网页登录失效")

    def schema(self, table):
        spec = self.tables[table]
        data = self.post(INFO, {"worksheetId": spec["worksheet_id"], "appId": spec["app_id"],
                                "getTemplate": True, "getViews": True})
        O.require(isinstance(data, dict), "表结构读取未确认", Incomplete)
        return data

    def rows(self, table, keyword="", *, equals=None):
        """按关键词或列精确等于筛选读该表全部命中行（逐页直到读完）；条数须等于 count。

        `equals=(控件 ID, 值, dataType)` 生成 filterControls 一项 `{controlId, dataType, spliceType: 1, filterType: 2,
        values: [值]}`；S-0-6 探针在公司表文本列（dataType 2）上实测为精确等于，其他列类型待演练验证。"""
        spec = self.tables[table]
        filters = []
        if equals is not None:
            control, value, data_type = equals
            if not (O.receipt(control) and isinstance(value, str) and value and type(data_type) is int):
                raise Refused("网页只读筛选条件无效")
            filters = [{"controlId": control, "dataType": data_type, "spliceType": 1, "filterType": 2,
                        "values": [value]}]
        result, total = [], None
        for page in range(1, PAGE_LIMIT + 1):
            data = self.post(ROWS, {
                "worksheetId": spec["worksheet_id"], "appId": spec["app_id"], "viewId": spec["view_id"],
                "pageSize": self.page_size, "pageIndex": page, "searchType": 1, "keyWords": keyword,
                "filterControls": filters, "fastFilters": [], "sortControls": [], "status": 1, "isUnRead": False,
                "notGetTotal": False})
            if not (isinstance(data, dict) and data.get("resultCode") == 1 and type(data.get("count")) is int
                    and isinstance(data.get("data"), list) and (total is None or data["count"] == total)):
                raise Incomplete("网页只读分页未确认")
            total = data["count"]
            batch = data["data"]
            if not all(isinstance(row, dict) and O.uuid_record(row.get("rowid")) for row in batch):
                raise Incomplete("网页只读行编号未确认")
            result.extend(batch)
            if len(batch) < self.page_size or len(result) >= total:
                break
        else:
            raise Incomplete("网页只读超过分页上限")
        if len(result) != total or len({row["rowid"].lower() for row in result}) != len(result):
            raise Incomplete("网页只读条数与总数不符")
        return result


def from_config(flow_config, token, *, relogin=None, transport=None):
    """按私有配置 `flow.web` 构造只读客户端：三张表各登记 worksheet_id、app_id、view_id 与列（列只供 flow 使用）。"""
    web = flow_config.get("web") if isinstance(flow_config, dict) else None
    # 0.6.5：`cache_dir`、`cache_ttl_hours` 是本地缓存设置（table_cache），不是表。
    O.require(isinstance(web, dict) and set(web) - CACHE_KEYS == set(TABLES), "网页只读表配置无效")
    tables = {name: {k: spec[k] for k in ("worksheet_id", "app_id", "view_id") if k in spec}
              for name, spec in web.items() if name in TABLES}
    return WebReader(tables, token, relogin=relogin, transport=transport)
