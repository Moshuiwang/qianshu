"""明道云公司、标签、资费三张表的官方接口只读客户端（0.10.0，替代网页会话只读 `web_read`）。

060 的 S-0-5 当时判定「官方凭据读不到这三张表」，原因是请求头 HAP-Appid 固定填了政策表所在应用；三张表在另一个应用，
请求头改填该表所属应用后个人令牌即可读取（2026-12-11 实测，返回行与网页读逐格一致）。本客户端不需要网页登录。

只放行两个读接口：GET 表结构、POST 行列表；只允许私有配置 `flow.web` 登记的三张表，其余一律拒绝、不发请求。
列表请求带 `useFieldIdAsKey`，返回行以控件 ID 为键、行号键为 `rowid`，与网页读接口同形，`flow.Lookup` 无需改动。
分页：按 pageIndex 翻页，末页不足一页即停；`total` 各页须一致，读到的条数须等于 `total`，行号不得重复。
"""

import httpx

from qianshu.mingdao import create_order as O
from qianshu.mingdao.web_read import CACHE_KEYS, TABLES, Incomplete, Refused

ORIGIN = "https://api.mingdao.com"
PAGE_SIZE = 200
PAGE_LIMIT = 100


class OfficialTableReader:
    def __init__(self, tables, token, *, transport=None, page_size=PAGE_SIZE, origin=ORIGIN):
        """`tables`：{"company"|"tag"|"tariff": {"worksheet_id", "app_id", "view_id"}}；`token` 为官方接口个人令牌。
        每张表的请求头 HAP-Appid 取该表登记的 app_id（表所属应用），不用政策表的应用标识。"""
        O.require(isinstance(tables, dict) and set(tables) <= set(TABLES) and all(
            isinstance(spec, dict) and all(O.receipt(spec.get(k)) for k in ("worksheet_id", "app_id", "view_id"))
            for spec in tables.values()), "官方只读表配置无效")
        O.require(O.secret_safe(token), "官方接口鉴权配置无效")
        self.tables = tables
        self._token = token
        self.origin = O.https_origin(origin)
        self.page_size = page_size
        # 与网页只读客户端同名的标志位：本客户端不登录，恒为 False（flow.ready 不再依赖它）。
        self.relogged = False
        options = {} if transport is None else {"transport": transport}
        self.client = httpx.Client(timeout=httpx.Timeout(O._READ_TIMEOUT, connect=O._CONNECT_TIMEOUT),
                                   follow_redirects=False, trust_env=False, **options)
        self.sent = 0

    def close(self):
        self.client.close()

    def _spec(self, table):
        if table not in self.tables:
            raise Refused("表不在只读授权内")
        return self.tables[table]

    def _send(self, table, method, suffix="", body=None):
        spec = self._spec(table)
        if (method, suffix) not in (("GET", ""), ("POST", "/rows/list")):
            raise Refused("官方接口不在只读授权内")
        url = f"{self.origin}/v3/app/worksheets/{spec['worksheet_id']}{suffix}"
        headers = {"Authorization": "Bearer " + self._token, "HAP-Appid": spec["app_id"]}
        self.sent += 1
        try:
            response = self.client.request(method, url, json=body, headers=headers)
        except httpx.HTTPError:
            raise Incomplete("官方只读请求未确认") from None
        if len(response.content) > O._LIMIT:
            raise Incomplete("官方接口响应超出限制")
        try:
            payload = O.decode(response.content)
        except Exception:
            raise Incomplete("官方只读响应未确认") from None
        if not (200 <= response.status_code < 300 and isinstance(payload, dict) and payload.get("success") is True
                and payload.get("error_code", 1) == 1 and isinstance(payload.get("data"), dict)):
            raise Incomplete("官方只读响应未确认")
        return payload["data"]

    def schema(self, table):
        return self._send(table, "GET")

    def rows(self, table, keyword="", *, equals=None):
        """按列精确等于筛选读该表全部命中行（逐页直到读完）；条数须等于 total。

        `equals=(控件 ID, 值, dataType)`：生成官方筛选 `{field, operator: "eq", value: [值]}`；dataType 是网页接口的参数，
        官方接口不需要，只为与网页客户端同签名而保留。关键词检索官方接口不支持，非空即拒绝（现有调用方都传空串）。"""
        spec = self._spec(table)
        if keyword not in ("", None):
            raise Refused("官方只读不支持关键词检索")
        body = {"viewId": spec["view_id"], "pageSize": self.page_size, "useFieldIdAsKey": True}
        if equals is not None:
            control, value, _data_type = equals
            if not (O.receipt(control) and isinstance(value, str) and value):
                raise Refused("官方只读筛选条件无效")
            body["filter"] = {"type": "group", "logic": "AND", "children": [
                {"type": "condition", "field": control, "operator": "eq", "value": [value]}]}
        result, total = [], None
        for page in range(1, PAGE_LIMIT + 1):
            data = self._send(table, "POST", "/rows/list", {**body, "pageIndex": page})
            batch = data.get("rows")
            if not (isinstance(batch, list) and type(data.get("total")) is int
                    and (total is None or data["total"] == total)):
                raise Incomplete("官方只读分页未确认")
            total = data["total"]
            if not all(isinstance(row, dict) and O.uuid_record(row.get("rowid")) for row in batch):
                raise Incomplete("官方只读行编号未确认")
            result.extend(batch)
            if len(batch) < self.page_size or len(result) >= total:
                break
        else:
            raise Incomplete("官方只读超过分页上限")
        if len(result) != total or len({row["rowid"].lower() for row in result}) != len(result):
            raise Incomplete("官方只读条数与总数不符")
        return result


def from_config(flow_config, token, *, transport=None):
    """按私有配置 `flow.web` 构造（配置段沿用原名，三张表各登记 worksheet_id、app_id、view_id 与列）。"""
    web = flow_config.get("web") if isinstance(flow_config, dict) else None
    O.require(isinstance(web, dict) and set(web) - CACHE_KEYS == set(TABLES), "官方只读表配置无效")
    tables = {name: {k: spec[k] for k in ("worksheet_id", "app_id", "view_id") if k in spec}
              for name, spec in web.items() if name in TABLES}
    return OfficialTableReader(tables, token, transport=transport)
