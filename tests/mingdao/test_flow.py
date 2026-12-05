"""060 flow（Trace #221 S-1-2）：合成服务端与合成数据，不连真实明道云。"""
import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from qianshu.mingdao import create_order as O
from qianshu.mingdao import flow as F
from test_create_order import private_export

OPTIONS = (Path(O.__file__).resolve().parents[3] / "rules" / "parse-options.tsv").read_bytes()
ORIGIN = "https://placeholder.invalid"
WS = "ws_policy"
ROWS = f"/v3/app/worksheets/{WS}/rows"
TOKEN = "vx-auth-efefefefefefefefefefefefefefefef"
APP = "cccccccc-dddd-4eee-aaaa-bbbbbbbbbbbb"
LOGIN = "zq-sens-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
H1 = "11111111-1111-4111-8111-111111111111"   # 同公司最新一条同类型「配置完成」历史政策
H2 = "12121212-1212-4212-8212-121212121212"   # 同公司较早的历史政策（旧产品记录）
CREATED = "22222222-2222-4222-8222-222222222222"
TAG_ID = "33333333-3333-4333-8333-333333333333"
COMPANY_ID = "44444444-4444-4444-8444-444444444444"
PKG_ROW = "55555555-5555-4555-8555-555555555555"
PKG_CUR = "66666666-6666-4666-8666-666666666666"
PKG_GIFT = "77777777-7777-4777-8777-777777777777"
OLD_CUR = "67676767-6767-4767-8767-676767676767"
OTHER_COMPANY = "88888888-8888-4888-8888-888888888888"
TARIFF_ID = "99999999-9999-4999-8999-999999999999"
OLD_TAG = "45454545-4545-4545-8545-454545454545"  # 历史政策关联的别的标签（与本条标签不同，不触发同标签查重）
COMPANY_A, COMPANY_B = "甲国", "乙国"   # 申请里俗称的「国家」，即公司识别名（合成）
SELECTS = {"policy_type": "政策类型", "benefit_type": "优惠类型", "trigger_once": "只触发一次",
           "repeat_bonus": "多买多送", "cancel_on_downgrade": "降包用户取消优惠",
           "maintain_mutual_exclusion_group": "互斥组"}


def fields():
    def spec(label, kind, draft=None, **extra):
        return {"label": label, "type": kind, **({"draft": draft} if draft else {}), **extra}
    result = {
        "c_name": spec("政策名称", 2, "policy_name"), "c_start": spec("开始日期", 15, "start_date"),
        "c_end": spec("结束日期", 15, "end_date"), "c_recharge": spec("充值天数", 6, "recharge_days"),
        "c_gift": spec("赠送天数", 6, "gift_days"), "c_scope": spec("用户范围", 2, "user_scope"),
        "c_tags": spec("用户标签", 29, "user_tags"),
        "c_pkgs": spec("节目包", 34, "packages", children={"k_cur": {"type": 29}, "k_gift": {"type": 29},
                                                         "k_price": {"type": 6}},
                       current={"control": "k_cur", "name_path": [0, "name"]},
                       gift={"control": "k_gift", "name_path": [0, "name"]}),
        "c_url": spec("任务审批链接", 2, "approval_url"),
        "c_company": spec("公司", 29, "company"),
        "c_mult": spec("生效倍数", 6, "effective_multiplier"),
        "c_company_id": spec("公司ID", 6), "c_status": spec("政策状态", 11), "c_member": spec("申请人", 26),
        "c_notify": spec("通知人群", 26),
        "c_generated": spec("回填字段", 2), "c_note": spec("模板备注", 2),
    }
    for key, label in SELECTS.items():
        result["c_" + key] = spec(label, 9 if key == "benefit_type" else 11, key)
    # 互斥组走私有映射，其余选项走表结构现查。
    result["c_maintain_mutual_exclusion_group"]["draft_values"] = {O.compact("是"): ["opt_mutex_yes"]}
    return result


def config():
    return {
        "fields": fields(), "readback_skip": [], "applicant_control": "c_member",
        "fixed": {"c_status": ["st_new"], "c_member": ["acc_owner"]},
        "create": {"endpoint": {"host": O._CREATE_HOST, "method": "POST", "path": O._CREATE_PATH},
                   "session_cookie": "placeholder_session", "response_id": ["data"],
                   "identifiers": {"worksheetId": WS, "appId": APP, "viewId": "view_all", "projectId": "proj"}},
        "official": {
            "origin": ORIGIN, "token_key": "PLACEHOLDER_TOKEN", "app_id_key": "PLACEHOLDER_APP",
            "status_control": "c_status",
            "status_map": {"st_new": "新建", "新建": "新建", "st_pending": "待审批", "待审批": "待审批",
                           "st_done": "配置完成", "配置完成": "配置完成", "st_cfg": "待配置", "待配置": "待配置"},
            "read": {"path": ROWS + "/{record_id}", "missing_status": 200, "missing_key": ["error_code"],
                     "missing_value": 12345},
            "search": {"path": ROWS + "/list", "name_control": "c_name", "view_ids": ["view_all"]},
            "tag_relation": {"name_keys": ["k_tagname"]},
            "logs": {"path": ROWS + "/{record_id}/logs"},
            "delete": {"path": ROWS + "/{record_id}", "method": "DELETE", "condition": None},
        },
        "flow": {
            "verified_combinations": [["定向政策", "赠送时长"]],
            "workflow_filled": ["c_generated"],
            "skip_write": ["c_notify"],
            "templates": {},
            "company_names": {},
            "history": {"view": "view_all", "company_name_control": "c_company_lookup",
                        "company_id_control": "c_company_id"},
        },
    }


def draft_values(today):
    return {"policy_name": "合成政策甲", "start_date": (today + timedelta(days=1)).isoformat(),
            "end_date": (today + timedelta(days=4)).isoformat(),
            "recharge_days": 30, "gift_days": 31, "user_scope": "占位草稿用户范围",
            "company": "合成公司", "user_tags": ["合成标签"], "maintain_mutual_exclusion_group": "是",
            "packages": [{"current_package": "合成当前包", "gift_package": "合成当前包_copy"}],
            "policy_type": "定向政策", "benefit_type": "赠送时长", "cancel_on_downgrade": "否",
            "trigger_once": "否", "repeat_bonus": "是", "effective_multiplier": 1}


def set_country(export, country):
    for draft in export["drafts"]:
        result = draft["field_results"]["country"]
        result["value"] = country
        result["statement"]["value"] = country


def add_named_draft(export, policy_id, name, main_start):
    """同一封申请里追加一条只换名称的政策（新名称有独立原文出处）。"""
    source = export["sources"][0]
    quote = f"policy_name（合成申请）{name}"
    start = len(source["text"])
    source["text"] += quote + "\n"
    draft = deepcopy(export["drafts"][0])
    span = {"source_id": "body", "start": start, "end": start + len(quote)}
    quotes = [{"span": span, "text": quote}]
    draft.update(policy_id=policy_id)
    draft["scope"] = {**draft["scope"], "id": policy_id, "main": {"source_id": "body", "start": main_start,
                                                                   "end": main_start + 1}}
    draft["policy_name"] = {"value": name, "uncertainty": None, "evidence": [{"text": quote, "start": start}]}
    result = draft["field_results"]["policy_name"]
    result.update(value=name, evidence=quotes)
    result["statement"].update(value=name, evidence=quotes)
    export["drafts"].append(draft)
    return export


class Server:
    """合成明道云：官方接口（httpx MockTransport）+ 网页建单连接替身。只有政策表可读（S-0-5）。"""

    def __init__(self, today):
        self.today = today

        def history(row_id, created, kind, *, cur, company_id="101", status=("st_done", "配置完成")):
            return {
                "rowId": row_id, "_createdAt": created, "_updatedAt": created,
                "c_name": "历史政策" + row_id[:4], "c_company_lookup": COMPANY_A,
                "c_company": [{"sid": COMPANY_ID, "name": "合成公司"}], "c_company_id": company_id,
                "c_policy_type": [{"key": "k1", "value": "定向政策"}],
                "c_benefit_type": [{"key": "k2", "value": kind}],
                "c_status": [{"key": status[0], "value": status[1]}],
                "c_start": "2026-01-01", "c_end": "2026-01-02", "c_recharge": "1", "c_gift": "2",
                "c_scope": "历史用户范围", "c_tags": 1, "c_pkgs": 1,
                "c_url": "https://placeholder.invalid/history-approval-" + row_id[:4], "c_mult": "1",
                "c_member": [{"accountId": "acc_owner", "name": "占位成员"}],
                "c_notify": [{"accountId": "acc_someone", "name": "占位通知人"}],
                "c_generated": "历史回填值", "c_note": "模板备注值-" + row_id[:4],
                **{"c_" + k: [{"key": "h_" + k, "value": "历史"}] for k in SELECTS
                   if k not in ("policy_type", "benefit_type")},
                "_cur": cur,
            }
        self.history = [history(H1, "2026-11-30 10:00:00", "赠送时长", cur=PKG_CUR),
                        history(H2, "2026-10-01 10:00:00", "升级权益", cur=OLD_CUR)]
        self.tags = {H1: [{"rowId": OLD_TAG, "k_tagname": "历史标签"}], H2: []}
        self.history[1]["c_tags"] = 0
        self.schema_fields = []
        for key in SELECTS:
            self.schema_fields.append({"id": "c_" + key, "options": [
                {"key": f"opt_{key}_{value}", "value": value}
                for value in ("是", "否", "定向政策", "公开政策", "赠送时长", "升级权益", "节目包资费")]})
        self.existing = []          # 平台已有政策（查重）
        self.search_pages = None    # {页号: (rows, total) 或 None=失败}
        self.created = None
        self.created_relations = {}
        self.workflow_value = "工作流回填值"
        self.drop_field = None
        self.delete_effect = "ok"   # ok / refused / still
        self.status = ("st_new", "新建")
        self.counts = {"create": 0, "delete": 0, "write": 0}
        self.response_shape = "recorded"
        self.requests = []
        self.payload = None
        self.fail_relations = set()       # 节目包关联读 503
        self.fail_tag_relations = set()   # 标签关联读 503
        self.fail_company_relations = set()  # 公司关联读 503
        self.tag_names = {TAG_ID: "合成标签"}
        self.logs = [self.log_entry("", "", "st_new", "新建")]
        self.on_logs = None         # 读状态历史时触发（模拟删前窗口内被人改动）
        self.view_status = None     # {视图: {状态 key}}；None 时各视图都回全部同公司记录
        self.fail_views = set()     # 按公司读政策时 503 的视图
        self.list_views = []        # 按公司读政策的视图顺序（数请求次数）
        self.tag_list_views = []    # 080（#259）：带标签关联筛选的读取视图顺序
        self.filters = []           # 按公司读政策的筛选条件（逐次）
        self.fail_filters = set()   # 筛选含这些控件时 503
        self.page_fault = {}        # {控件: "no_signal" | "short"}：筛选含该控件时分页信号不全
        self.list_company_null = False  # 列表里公司关联控件为 null
        self.list_override = {}     # {控件: 单元格值}：筛选含该控件时返回行的该单元格改写为此值

    @staticmethod
    def log_entry(old_value, old_text, new_value, new_text):
        return {"operator": {}, "content": {"type": 1, "_createdAt": "2026-11-20 08:00:00", "logData": [{
            "id": "c_status", "name": "政策状态", "type": 11, "editType": 1, "isDeleted": False,
            "oldValue": old_value, "oldText": old_text, "newValue": new_value, "newText": new_text}]}}

    def package_rows(self, row):
        return [{"rowId": PKG_ROW, "k_cur": [{"sid": row["_cur"], "name": "合成当前包"}],
                 "k_gift": [{"sid": PKG_GIFT, "name": "合成当前包_copy"}], "k_price": "3.00"}]

    @staticmethod
    def ok(data, **outer):
        return httpx.Response(200, json={"success": True, "error_code": 1, "data": data, **outer})

    def public(self, row):
        return {k: v for k, v in row.items() if not k.startswith("_cur")}

    def company_sids(self, row):
        """公司关联：单元格是明细时取明细，否则同 /relations/c_company 的回答。"""
        cell = row.get("c_company")
        return [e["sid"] for e in cell] if isinstance(cell, list) else [COMPANY_ID]

    def matches(self, row, condition):
        """080（#259）：按真实接口实测口径模拟筛选：「公司名称」eq；公司关联 eq sid；标签关联 in [sid…]（任一命中）。"""
        field, operator, value = condition["field"], condition["operator"], condition["value"]
        if field == "c_company_lookup":
            assert operator == "eq"
            return row["c_company_lookup"] == value
        if field == "c_company":
            assert operator == "eq" and isinstance(value, str)
            return value.lower() in [s.lower() for s in self.company_sids(row)]
        if field == "c_tags":
            assert operator == "in" and isinstance(value, list) and value
            return bool({t["rowId"].lower() for t in self.tags.get(row["rowId"], [])} & {v.lower() for v in value})
        raise AssertionError(condition)

    def list_shape(self, row, fields):
        """列表接口返回形态：list_company_null 为真时公司关联控件为 null（与真实列表一致）；
        list_override 按 {控件: 值} 改写带该控件筛选的读取所返回的单元格（模拟筛选结果与单元格矛盾）。"""
        row = dict(row)
        if self.list_company_null:
            row["c_company"] = None
        for control, value in self.list_override.items():
            if control in fields:
                row[control] = value
        return row

    def official(self, request):
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        path, method = request.url.path, request.method
        self.requests.append((method, path))
        if method == "POST":
            assert path == ROWS + "/list"
            body = json.loads(request.content)
            children = body["filter"]["children"]
            condition = children[0]
            if condition["field"] == "c_company_lookup":
                self.filters.append(children)
                fields = {c["field"] for c in children}
                # 0.7.0（#251）：view_status 不为 None 时按视图只回登记状态的记录（模拟各视图按状态筛选）。
                (self.tag_list_views if "c_tags" in fields else self.list_views).append(body["viewId"])
                if body["viewId"] in self.fail_views or fields & self.fail_filters:
                    return httpx.Response(503, json={"success": False})
                if any(c["field"] in ("c_tags", "c_company") and c["value"] in ([], "") for c in children):
                    # 真实接口：in [] 报「过滤条件错误」430054
                    return httpx.Response(200, json={"success": False, "error_code": 430054})
                allowed = None if self.view_status is None else self.view_status.get(body["viewId"], set())
                rows = [self.public(r) for r in self.history if all(self.matches(r, c) for c in children)
                        and (allowed is None or r["c_status"][0]["key"] in allowed)]
                rows = [self.list_shape(r, fields) for r in rows]
                fault = next((self.page_fault[f] for f in fields if f in self.page_fault), None)
                if fault == "no_signal":
                    return self.ok({"rows": rows})                          # 不回 total / hasMore
                if fault == "short":
                    return self.ok({"rows": rows, "total": len(rows) + 1})  # 声称还有一条，下一页读不到新行
                return self.ok({"rows": rows, "total": len(rows)})
            assert condition["field"] == "c_name"
            if self.search_pages is not None:
                page = self.search_pages.get(body["pageIndex"])
                if page is None:
                    return httpx.Response(503, json={"success": False})
                rows, total = page
                return self.ok({"rows": rows, "total": total})
            if condition["operator"] == "contains":
                rows = [r for r in self.existing if condition["value"] in r["c_name"]]
            else:
                rows = [r for r in self.existing if r["c_name"] == condition["value"]]
            return self.ok({"rows": rows, "total": len(rows)})
        if method == "GET" and path == f"/v3/app/worksheets/{WS}":
            return self.ok({"fields": self.schema_fields})
        for row in self.history:
            base = f"{ROWS}/{row['rowId']}"
            if path == base:
                return self.ok(self.public(row))
            if path == base + "/relations/c_pkgs" and row["rowId"] in self.fail_relations:
                return httpx.Response(503, json={"success": False})
            if path == base + "/relations/c_pkgs":
                rows = self.package_rows(row)
                return self.ok({"rows": rows, "total": len(rows)})
            if path == base + "/relations/c_company":
                if row["rowId"] in self.fail_company_relations:
                    return httpx.Response(503, json={"success": False})
                rows = [{"rowId": sid, "name": "合成公司"} for sid in self.company_sids(row)]
                return self.ok({"rows": rows, "total": len(rows)})
            if path == base + "/relations/c_tags" and row["rowId"] in self.fail_tag_relations:
                return httpx.Response(503, json={"success": False})
            if path == base + "/relations/c_tags":
                rows = self.tags[row["rowId"]]
                return self.ok({"rows": rows, "total": len(rows)})
        if path.startswith(f"{ROWS}/{CREATED}"):
            if path.endswith("/logs"):
                if self.on_logs is not None:
                    self.on_logs()
                if self.logs is None:
                    return httpx.Response(503, json={"success": False})
                return self.ok({"logs": self.logs})
            if "/relations/" in path:
                rows = self.created_relations.get(path.rsplit("/", 1)[-1], [])
                return self.ok({"rows": rows, "total": len(rows)})
            if method == "DELETE":
                self.counts["delete"] += 1
                self.counts["write"] += 1
                if self.delete_effect == "refused":
                    return httpx.Response(200, json={"success": False, "error_code": 50013})
                if self.delete_effect == "ok":
                    self.created = None
                return self.ok(None)
            if self.created is None:
                return httpx.Response(200, json={"success": False, "error_code": 12345})
            return self.ok(self.created)
        if method == "GET" and path.startswith(ROWS + "/"):
            return httpx.Response(200, json={"success": False, "error_code": 12345})
        raise AssertionError((method, path))

    def connection(self, host, **kwargs):
        server = self

        class Connection:
            sock = SimpleNamespace(settimeout=lambda seconds: None)
            response_class = None

            def set_debuglevel(self, level):
                pass

            def connect(self):
                assert host == O._CREATE_HOST

            def putrequest(self, method, path, **kwargs):
                assert (method, path) == ("POST", O._CREATE_PATH)

            def putheader(self, header, value):
                if header == "Authorization":
                    assert value == "md_pss_id " + LOGIN

            def endheaders(self, body):
                server.counts["create"] += 1
                server.counts["write"] += 1
                payload = json.loads(body)
                cells = {c["controlId"]: c["value"] for c in payload["receiveControls"]}
                server.payload = cells
                record = {"rowId": CREATED, "_updatedAt": "2026-11-20 08:00:01"}
                spec = {**config()["fields"], **server.extra_fields}
                for control, value in cells.items():
                    kind = spec[control]["type"]
                    if kind == 29:
                        items = json.loads(value)
                        server.created_relations[control] = [
                            {"rowId": i["sid"], **({"k_tagname": server.tag_names[i["sid"]]} if control == "c_tags"
                                                   else {})} for i in items]
                        record[control] = len(items)
                    elif kind == 34:
                        server.created_relations[control] = [
                            {"rowId": PKG_ROW, **{c["controlId"]: (json.loads(c["value"]) if c["value"].startswith("[")
                                                                   else c["value"]) for c in row}}
                            for row in json.loads(value)]
                        for row in server.created_relations[control]:
                            row["k_cur"] = [{**row["k_cur"][0], "name": "合成当前包"}]
                            row["k_gift"] = [{**row["k_gift"][0], "name": "合成当前包_copy"}]
                        record[control] = len(json.loads(value))
                    elif kind in (9, 10, 11):
                        record[control] = [{"key": k, "value": "显示"} for k in json.loads(value)]
                    elif kind == 26:
                        record[control] = [{"accountId": a["accountId"], "name": "占位"} for a in json.loads(value)]
                    else:
                        record[control] = value
                record["c_status"] = [{"key": server.status[0], "value": server.status[1]}]
                record["c_generated"] = server.workflow_value
                if server.drop_field:
                    del record[server.drop_field]
                server.created = record

            def getresponse(self):
                shapes = {
                    "recorded": {"state": 1, "data": {"resultCode": 1, "data": {"rowid": CREATED, "ctime": "x"}}},
                    "flat": {"data": CREATED},
                    "rejected": {"state": 1, "data": {"resultCode": 3, "data": {}}},
                }
                body = O.compact(shapes[server.response_shape]).encode()
                raw = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
                response = self.response_class(SimpleNamespace(makefile=lambda _: BytesIO(raw)))
                response.begin()
                return response

            def close(self):
                pass

        return Connection()

    extra_fields = {}


@pytest.fixture
def env():
    now = datetime.now(UTC)
    today = now.date()
    server = Server(today)
    cfg = config()
    # 默认带网页只读客户端（标签、资费、公司现查）；传 web=None 时整批不建。
    fake = Web(today)
    cfg["flow"]["web"] = {
        "company": {**WEB_TABLES["company"], "columns": COMPANY_COLS},
        "tag": {**WEB_TABLES["tag"], "columns": TAG_COLS},
        "tariff": {**WEB_TABLES["tariff"], "columns": TARIFF_COLS},
    }
    fake.reader = lambda **kw: W.from_config(cfg["flow"], fake.token, relogin=fake.relogin,
                                             transport=httpx.MockTransport(fake.handler), **kw)

    def make(**changes):
        options = dict(transport=httpx.MockTransport(server.official), connect=server.connection,
                       clock=lambda: now.timestamp(), web=fake.reader())
        options.update(changes)
        return F.Flow(options.pop("config", cfg), official_token=TOKEN, official_app_id=APP, login_token=LOGIN,
                      options_data=OPTIONS, **options)

    def export(**overrides):
        values = {**draft_values(today), **overrides}
        result = private_export(values)
        set_country(result, COMPANY_A)
        return result

    return SimpleNamespace(server=server, config=cfg, make=make, export=export, today=today, web=fake)


def only(results):
    assert len(results) == 1
    return results[0]


def built(env, mode="正式", export=None, company=COMPANY_A):
    result = only(env.make().plan(export or env.export(), mode, company))
    assert isinstance(result, F.Buildable), result
    return result.item


# ---------------------------------------------------------------- plan

def test_plan_buildable_values_and_read_only(env):
    item = built(env)
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert cells["c_name"] == "合成政策甲"
    assert json.loads(cells["c_tags"]) == [{"sid": TAG_ID}]            # 标签表现查
    assert json.loads(cells["c_company"]) == [{"sid": COMPANY_ID}]
    assert cells["c_company_id"] == "101"                              # 公司ID 取同公司最近一条
    assert json.loads(cells["c_pkgs"])[0][0] == {"controlId": "k_cur", "value": O.compact([{"sid": PKG_CUR}])}
    assert cells["c_benefit_type"] == '["opt_benefit_type_赠送时长"]'  # 表结构现查选项
    assert cells["c_maintain_mutual_exclusion_group"] == '["opt_mutex_yes"]'  # 私有映射，来自解析
    assert cells["c_cancel_on_downgrade"] == '["opt_cancel_on_downgrade_否"]'  # 来自解析，不取模板
    assert cells["c_url"] == F.APPROVAL_PENDING and not item.approval_bound
    assert cells["c_note"] == "模板备注值-1111"                        # 照抄同类型最新一条
    assert "c_notify" not in cells                                     # 不写，不从模板取
    assert set(item.written) == set(env.config["fields"]) - {"c_notify"}
    assert env.server.counts["write"] == 0
    assert all(method in ("GET", "POST") for method, _ in env.server.requests)
    bound = env.make().bind_approval(item, "https://feishu.cn/docx/Synthetic1")
    assert bound.approval_bound


@pytest.mark.parametrize(("change", "reason"), [
    ("mutex_no", "互斥组须为是"),
    ("public", "政策类型与用户标签不一致"),
    ("trigger_yes", "触发次数、多买多送或生效倍数须人工确认"),
    ("missing_field", "缺少可核证据"),
    ("no_type_history", "本公司缺该类型历史政策"),
    ("no_company", "本公司在公司表中查不到"),
    ("two_companies", "公司不确定：需申请人补充"),
    ("new_tag", "缺标签：需配置人先建"),
    ("no_package", "本条缺节目包"),
    ("no_option", "本条缺字段「多买多送」的选项"),
    ("same_name", "平台已有同名记录"),
    ("search_incomplete", "平台查重分页不完整"),
    ("no_company_name", "整封不建"),
])
def test_each_skip_reason(env, change, reason):
    server, cfg = env.server, env.config
    kwargs = {}
    company = COMPANY_A
    if change == "mutex_no":
        kwargs["maintain_mutual_exclusion_group"] = "否"
    elif change == "public":
        kwargs["policy_type"] = "公开政策"
    elif change == "trigger_yes":
        kwargs["trigger_once"] = "是"
    elif change == "no_type_history":
        server.history[0]["c_status"] = [{"key": "st_new", "value": "新建"}]
    elif change == "type_tie":
        server.history[1].update(c_benefit_type=[{"key": "k2", "value": "赠送时长"}],
                                 _createdAt=server.history[0]["_createdAt"])
    elif change == "no_company":
        company = COMPANY_B
    elif change == "two_companies":
        env.web.tables["company"].append({"rowid": OTHER_COMPANY, "f_name_cn": COMPANY_A, "f_code": "AB",
                                          "f_id": "202"})
    elif change == "company_id_conflict":
        server.history[1]["c_company_id"] = "202"
    elif change == "new_tag":
        env.web.tables["tag"][0]["f_tag_name"] = "合成标签 "   # 逐字不同即查不到
    elif change == "no_package":
        server.package_rows = lambda row: [{"rowId": PKG_ROW, "k_cur": [{"sid": PKG_CUR, "name": "别的包"}],
                                            "k_gift": [{"sid": PKG_GIFT, "name": "合成当前包_copy"}],
                                            "k_price": "3.00"}]
    elif change == "no_option":
        for spec in server.schema_fields:
            if spec["id"] == "c_repeat_bonus":
                spec["options"] = []
    elif change == "same_name":
        server.existing.append({"rowId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "c_name": "合成政策甲"})
    elif change == "search_incomplete":
        server.search_pages = {1: ([], 2), 2: None}
    elif change == "no_company_name":
        company = ""
    export = env.export(**kwargs)
    if change == "missing_field":
        export["drafts"][0]["field_results"]["user_scope"]["needs_confirmation"] = True
    if change == "no_company":
        set_country(export, COMPANY_B)
    result = only(env.make().plan(export, "正式", company))
    assert isinstance(result, F.Skip), result
    assert reason in result.reason
    assert env.server.counts["write"] == 0


def test_package_uses_latest_history_row(env):
    # 两条历史都含该包对：取最近一条（同名包有新旧两条产品记录）。
    env.server.history[1]["c_benefit_type"] = [{"key": "k2", "value": "升级权益"}]
    item = built(env)
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert PKG_CUR in cells["c_pkgs"] and OLD_CUR not in cells["c_pkgs"]
    env.server.history[0]["c_pkgs"] = 0     # 最近一条没有子表行 → 回落到更早的一条
    item = built(env)
    assert OLD_CUR in {c["controlId"]: c["value"] for c in item.controls}["c_pkgs"]


def test_tag_lookup_is_replaceable(env):
    calls = []

    def table_lookup(lookup, context, names, end_date):
        calls.append((context.company, tuple(names)))
        raise F.Missing("标签表无读权限，本条不建")
    result = only(env.make(tag_lookup=table_lookup).plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and "标签表无读权限" in result.reason
    assert calls == [(COMPANY_ID, ("合成标签",))]


@pytest.fixture
def tariff_env(env, monkeypatch):
    """资费条目：表单登记资费关联字段；草稿取值在 order_fields 之后补入（解析侧资费已有专测）。"""
    extra = {"c_tariff": {"label": "关联资费", "type": 29, "draft": "tariff"},
             "c_amount_mode": {"label": "指定金额方式", "type": 11, "draft": "amount_mode"}}
    env.config["fields"].update(extra)
    monkeypatch.setattr(Server, "extra_fields", extra)
    env.server.schema_fields.append({"id": "c_amount_mode", "options": [{"key": "opt_tariff", "value": "节目包资费"}]})
    original = O.order_fields

    def with_tariff(*args, **kwargs):
        values, inactive, adjustments, excerpts, pending = original(*args, **kwargs)
        values.update(amount_mode="节目包资费",
                      tariff={"base_package": "合成当前包", "price_plan": "套餐A", "unit": "月", "version": "v1"})
        return values, set(inactive) - {"amount_mode", "tariff"}, adjustments, excerpts, pending
    monkeypatch.setattr(O, "order_fields", with_tariff)
    for row in env.server.history:
        row["c_tariff"] = [{"sid": TARIFF_ID, "name": "合成当前包-月-套餐A"}] if row["rowId"] == H2 else []
        row["c_amount_mode"] = [{"key": "opt_tariff", "value": "节目包资费"}]
    return env


def test_web_tariff_written_with_amount_mode(tariff_env):
    result = only(tariff_env.make().plan(tariff_env.export(), "正式", COMPANY_A))
    cells = {c["controlId"]: c["value"] for c in result.item.controls}
    assert json.loads(cells["c_tariff"]) == [{"sid": TARIFF_ID}]
    assert cells["c_amount_mode"] == '["opt_tariff"]'


def test_test_mode_skips_combination_list_and_prefixes_name(env):
    env.config["flow"]["verified_combinations"] = []
    # 0.6.4（G673）：正式档也不再查已验证组合清单。
    assert isinstance(only(env.make().plan(env.export(), "正式", COMPANY_A)), F.Buildable)
    item = built(env, mode="测试")
    assert item.name == "【测试】合成政策甲" and item.is_test
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert cells["c_name"] == "【测试】合成政策甲"
    assert cells["c_url"] == F.APPROVAL_PENDING and not item.approval_bound   # 合同 v1.2：同走 bind_approval


def test_test_mode_never_writes_template_approval_link(env):
    flow = env.make()
    item = built(env, mode="测试")
    template_link = env.server.history[0]["c_url"]
    assert all(template_link not in c["value"] for c in item.controls)
    assert isinstance(flow.create(item), F.Failed) and env.server.counts["create"] == 0   # 未绑定不建
    bound = flow.bind_approval(item, "https://feishu.cn/docx/SyntheticTest1")
    assert flow.create(bound) == F.Created(CREATED)
    assert env.server.payload["c_url"] == "https://feishu.cn/docx/SyntheticTest1"
    assert template_link not in json.dumps(env.server.payload, ensure_ascii=False)


def test_test_mode_builds_at_most_one(env):
    export = add_named_draft(env.export(), "p2", "合成政策乙", 1)
    results = env.make().plan(export, "测试", COMPANY_A)
    assert isinstance(results[0], F.Buildable)
    assert isinstance(results[1], F.Skip) and "至多建 1 张" in results[1].reason
    both = env.make().plan(export, "正式", COMPANY_A)
    assert all(isinstance(r, F.Buildable) for r in both)


def test_same_name_in_batch_none_built(env):
    export = env.export()
    twin = deepcopy(export["drafts"][0])
    twin["policy_id"] = "p2"
    twin["scope"] = {**twin["scope"], "id": "p2", "main": {"source_id": "body", "start": 1, "end": 2}}
    export["drafts"].append(twin)
    results = env.make().plan(export, "正式", COMPANY_A)
    assert len(results) == 2 and all(isinstance(r, F.Skip) and "重名" in r.reason for r in results)
    assert F.name_key("合成　政策") == F.name_key("合成 政策")


def test_multi_company_only_missing_one_skipped(env):
    """A 公司前置齐全可建；B 公司（无历史政策、未预配兜底）只该条不建。"""
    assert isinstance(only(env.make().plan(env.export(), "正式", COMPANY_A)), F.Buildable)
    b_export = env.export()
    set_country(b_export, COMPANY_B)
    b = only(env.make().plan(b_export, "正式", COMPANY_B))
    assert isinstance(b, F.Skip) and b.reason.startswith("本公司")
    # 公司识别名到政策表「公司名称」查找值的全局映射（如国家名别称），从配置读取。
    env.config["flow"]["company_names"] = {COMPANY_B: COMPANY_A}
    b = only(env.make().plan(b_export, "正式", COMPANY_B))
    assert isinstance(b, F.Buildable) and b.item.company == COMPANY_B


def test_template_fallback_to_registered_row(env):
    env.server.history[0]["c_status"] = [{"key": "st_new", "value": "新建"}]
    assert "本公司缺该类型历史政策" in only(env.make().plan(env.export(), "正式", COMPANY_A)).reason
    env.config["flow"]["templates"] = {COMPANY_A: H2}
    item = built(env)
    assert {c["controlId"]: c["value"] for c in item.controls}["c_note"] == "模板备注值-1212"


def test_config_rejects_web_formula_fields_and_protected_exclusions(env):
    bad = deepcopy(env.config)
    bad["fields"]["c_note"]["label"] = "companyId"
    with pytest.raises(O.Stop, match="网页公式字段"):
        env.make(config=bad)
    for key in ("workflow_filled", "skip_write"):
        bad = deepcopy(env.config)
        bad["flow"][key] = ["c_company_id"]
        with pytest.raises(O.Stop, match="清单无效"):
            env.make(config=bad)


# ---------------------------------------------------------------- create

def test_create_reads_record_id_from_recorded_shape(env):
    flow = env.make()
    item = flow.bind_approval(built(env), "https://feishu.cn/docx/Synthetic1")
    assert flow.create(item) == F.Created(CREATED)
    assert env.server.counts["create"] == 1
    assert env.server.payload["c_url"] == "https://feishu.cn/docx/Synthetic1"


@pytest.mark.parametrize("shape", ["flat", "rejected"])
def test_create_unrecognized_response_is_unknown_not_resent(env, shape):
    env.server.response_shape = shape
    flow = env.make()
    item = flow.bind_approval(built(env), "https://feishu.cn/docx/Synthetic1")
    assert isinstance(flow.create(item), F.Unknown)
    assert env.server.counts["create"] == 1


def test_create_refuses_unbound_or_dry_run(env):
    flow = env.make()
    assert isinstance(flow.create(built(env)), F.Failed)
    dry = built(env, mode="演练")
    assert isinstance(flow.create(flow.bind_approval(dry, "https://feishu.cn/docx/S1")), F.Failed)
    assert env.server.counts["create"] == 0


def test_create_connect_failure_is_failed(env):
    def refuse(host, **kwargs):
        raise OSError("connect refused")
    flow = env.make(connect=refuse)
    item = flow.bind_approval(built(env), "https://feishu.cn/docx/Synthetic1")
    assert isinstance(flow.create(item), F.Failed)


# ---------------------------------------------------------------- readback

def created_item(env, mode="测试", flow=None):
    flow = flow or env.make()
    item = flow.bind_approval(built(env, mode=mode), "https://feishu.cn/docx/Synthetic1")
    assert flow.create(item) == F.Created(CREATED)
    return flow, item


def test_readback_match_excludes_workflow_fields_with_count(env):
    flow, item = created_item(env, mode="正式")
    assert flow.readback(CREATED, item) == F.Match(checked=len(item.controls) - 1, excluded=("回填字段",))


def test_readback_tariff_checks_written_relation_id(tariff_env):
    flow, item = created_item(tariff_env, mode="正式")
    assert isinstance(flow.readback(CREATED, item), F.Match)
    tariff_env.server.created_relations["c_tariff"] = [{"rowId": OTHER_COMPANY}]
    assert flow.readback(CREATED, item) == F.Mismatch(("关联资费",))


def test_readback_missing_field_is_mismatch(env):
    env.server.drop_field = "c_scope"
    flow, item = created_item(env)
    assert flow.readback(CREATED, item) == F.Mismatch(("用户范围",))


def test_readback_wrong_relation_is_mismatch(env):
    flow, item = created_item(env)
    env.server.created_relations["c_tags"] = [{"rowId": OTHER_COMPANY}]
    assert flow.readback(CREATED, item) == F.Mismatch(("用户标签",))


def test_readback_workflow_field_not_excluded_without_config(env):
    env.config["flow"]["workflow_filled"] = []
    flow, item = created_item(env)
    assert flow.readback(CREATED, item) == F.Mismatch(("回填字段",))


# ---------------------------------------------------------------- delete_test

def test_delete_test_success(env, caplog):
    flow, item = created_item(env)
    with caplog.at_level("WARNING"):
        assert flow.delete_test(CREATED, item.name) == F.Deleted(CREATED)
    assert env.server.counts["delete"] == 1
    assert "approval_delete_history proven=1 reason=ok" in caplog.text


def test_delete_test_record_id_mismatch_refused(env):
    """0.6.4.3：回读到的记录 ID 与台账不一致即不删（D15 三项之一）。"""
    flow, item = created_item(env)
    env.server.created["rowId"] = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    result = flow.delete_test(CREATED, item.name)
    # 官方详情校验先拦下（记录编号未确认），兜底还有 _delete_mismatch 的记录 ID 比对；两者都是「未删除」。
    assert isinstance(result, F.Failed) and result.reason.endswith("未删除")
    assert env.server.counts["delete"] == 0


@pytest.mark.parametrize(("change", "reason"), [
    ("name", "名称与台账不一致"),
    ("status", "状态不是「新建」"),
    ("missing", "回读不到记录"),
    ("not_test", "名称不是测试单"),
])
def test_delete_test_precheck_refuses(env, change, reason):
    flow, item = created_item(env)
    name = item.name
    if change == "name":
        name = "【测试】别的名称"
    elif change == "status":
        env.server.created["c_status"] = [{"key": "st_pending", "value": "待审批"}]
    elif change == "missing":
        env.server.created = None
    elif change == "not_test":
        name = "合成政策甲"
    result = flow.delete_test(CREATED, name)
    assert isinstance(result, F.Failed) and reason in result.reason
    assert env.server.counts["delete"] == 0


def test_delete_refused_not_retried(env):
    env.server.delete_effect = "refused"
    flow, item = created_item(env)
    result = flow.delete_test(CREATED, item.name)
    assert isinstance(result, F.Failed) and "50013" in result.reason
    assert env.server.counts["delete"] == 1
    assert env.server.created is not None


def test_delete_success_but_still_readable_is_unknown(env):
    env.server.delete_effect = "still"
    flow, item = created_item(env)
    assert isinstance(flow.delete_test(CREATED, item.name), F.Unknown)
    assert env.server.counts["delete"] == 1


# ---------------------------------------------------------------- 网页只读现查（S-0-6）

from qianshu.mingdao import web_read as W  # noqa: E402

WEB_TABLES = {name: {"worksheet_id": "ws_web_" + name, "app_id": "app_other", "view_id": "view_" + name}
              for name in W.TABLES}
COMPANY_COLS = {"name_cn": "f_name_cn", "code": "f_code", "id": "f_id", "country_id": "f_country"}
TAG_COLS = {"name": "f_tag_name", "end": "f_tag_end"}
TARIFF_COLS = {"company": "f_rate_company", "package": "f_pkg", "price_plan": "f_plan",
               "unit": "f_unit", "version": "f_ver", "start": "f_rate_start", "end": "f_rate_end"}


class Web:
    """合成网页读接口：GetWorksheetInfo / GetFilterRows（count 总数，无续页标志）。"""

    def __init__(self, today):
        rate = {"f_pkg": "合成当前包", "f_plan": "套餐A", "f_unit": "月", "f_ver": "v1",
                "f_rate_start": "2026-01-01 00:00:00", "f_rate_end": (today + timedelta(days=365)).isoformat() + " 00:00:00"}
        self.tokens = ["tok-old-aaaaaaaaaaaa", "tok-new-bbbbbbbbbbbb"]
        self.valid = {"tok-old-aaaaaaaaaaaa"}
        self.relogins = 0
        self.calls = []
        self.count_bias = 0
        self.bodies = []
        self.keyword_exact = False  # True：关键词只命中逐字相等的列值（模拟搜索不带出影子标签）
        self.tables = {
            "company": [{"rowid": COMPANY_ID, "f_name_cn": COMPANY_A, "f_code": "AA", "f_id": "101", "f_country": "C1"}],
            "tag": [{"rowid": TAG_ID, "f_tag_name": "合成标签", "ctime": "2026-11-29 08:00:00",
                     "f_tag_end": (today + timedelta(days=30)).isoformat() + " 00:00:00"}],
            "tariff": [{"rowid": TARIFF_ID, "f_rate_company": json.dumps([{"sid": COMPANY_ID}]), **rate},
                       {"rowid": OTHER_COMPANY, "f_rate_company": json.dumps([{"sid": OTHER_COMPANY}]), **rate}],
        }

    def token(self):
        return self.tokens[min(self.relogins, 1)]

    def relogin(self):
        self.relogins += 1

    def handler(self, request):
        body = json.loads(request.content)
        self.calls.append((request.url.path, body.get("worksheetId")))
        self.bodies.append(body)
        assert request.url.host == "www.mingdao.com" and request.method == "POST"
        if request.headers["Authorization"].removeprefix("md_pss_id ") not in self.valid:
            return httpx.Response(401, json={"state": 0, "exception": "帐号已退出"})
        table = next(k for k, v in WEB_TABLES.items() if v["worksheet_id"] == body["worksheetId"])
        if request.url.path == W.INFO:
            return httpx.Response(200, json={"state": 1, "data": {"controls": []}})
        keyword = body["keyWords"]
        rows = [r for r in self.tables[table] if (not keyword or any(
            (keyword == str(v)) if self.keyword_exact else (keyword in str(v)) for v in r.values()))
            and all(str(r.get(f["controlId"])) in f["values"] for f in body["filterControls"])]
        size, page = body["pageSize"], body["pageIndex"]
        chunk = rows[(page - 1) * size: page * size]
        return httpx.Response(200, json={"state": 1, "data": {"resultCode": 1, "count": len(rows) + self.count_bias,
                                                              "data": chunk}})


@pytest.fixture
def web(env):
    return env.web


def web_plan(env, web, export=None, mode="正式", **kwargs):
    return only(env.make(web=web.reader(), **kwargs).plan(export or env.export(), mode, COMPANY_A))


def test_web_reader_refuses_other_endpoints_and_tables(web):
    reader = web.reader()
    with pytest.raises(W.Refused, match="接口不在只读授权内"):
        reader.post("/api/Worksheet/AddWorksheetRow", {"worksheetId": WEB_TABLES["tag"]["worksheet_id"]})
    with pytest.raises(W.Refused, match="接口不在只读授权内"):
        reader.post("/api/Worksheet/DeleteWorksheetRow", {"worksheetId": WEB_TABLES["tag"]["worksheet_id"]})
    with pytest.raises(W.Refused, match="表不在只读授权内"):
        reader.post(W.ROWS, {"worksheetId": WS})
    assert web.calls == [] and reader.sent == 0
    assert reader.schema("company") == {"controls": []}


def test_web_reader_count_mismatch_is_incomplete(web):
    web.count_bias = 1
    with pytest.raises(W.Incomplete, match="条数与总数不符"):
        web.reader().rows("tag", "合成标签")


def test_web_reader_relogs_once(web):
    web.valid = {"tok-new-bbbbbbbbbbbb"}
    assert len(web.reader().rows("tag", "合成标签")) == 1
    assert web.relogins == 1
    web.valid = set()
    web.relogins = 0
    with pytest.raises(W.LoginExpired):
        web.reader().rows("tag", "合成标签")
    assert web.relogins == 1


def test_web_login_expired_skips_whole_batch(env, web):
    web.valid = set()
    export = add_named_draft(env.export(), "p2", "合成政策乙", 1)
    results = env.make(web=web.reader()).plan(export, "正式", COMPANY_A)
    assert len(results) == 2 and all(isinstance(r, F.Skip) and r.reason == F.LOGIN_EXPIRED for r in results)


def test_web_company_tag_and_creation_time(env, web):
    result = web_plan(env, web)
    assert isinstance(result, F.Buildable), result
    cells = {c["controlId"]: c["value"] for c in result.item.controls}
    assert json.loads(cells["c_company"]) == [{"sid": COMPANY_ID}] and cells["c_company_id"] == "101"
    assert json.loads(cells["c_tags"]) == [{"sid": TAG_ID}]
    assert result.item.tag_created == (("合成标签", "2026-11-29 08:00:00"),)
    paths = {path for path, _ in web.calls}
    assert paths == {W.ROWS} and {ws for _, ws in web.calls} <= {t["worksheet_id"] for t in WEB_TABLES.values()}


def test_web_tag_missing_or_r8(env, web):
    web.tables["tag"][0]["f_tag_name"] = "合成标签_新"
    assert web_plan(env, web).reason == "缺标签：需配置人先建"
    web.tables["tag"][0].update(f_tag_name="合成标签", f_tag_end=env.today.isoformat())
    assert "R8" in web_plan(env, web).reason


def test_g620_same_name_two_companies_without_keyword_not_built(env, web):
    web.tables["company"].append({"rowid": OTHER_COMPANY, "f_name_cn": COMPANY_A, "f_code": "AB", "f_id": "202"})
    result = web_plan(env, web)
    assert isinstance(result, F.Skip) and result.reason == F.UNCERTAIN_COMPANY == "公司不确定：需申请人补充"
    env.config["flow"]["company_codes"] = {"合成公司": "AA"}   # rules/companies.txt 关键词所得公司 → Code
    assert isinstance(web_plan(env, web), F.Buildable)


def test_web_tariff_found_and_missing(tariff_env, web):
    result = web_plan(tariff_env, web)
    assert isinstance(result, F.Buildable), result
    assert json.loads({c["controlId"]: c["value"] for c in result.item.controls}["c_tariff"]) == [{"sid": TARIFF_ID}]
    web.tables["tariff"][0]["f_rate_company"] = json.dumps([{"sid": OTHER_COMPANY}])
    assert web_plan(tariff_env, web).reason == "本条资费行查不到或不唯一"


# ---------------------------------------------------------------- #225 清单读取入口

def test_checklist_combo_overrides_company_level(env):
    checklist = {"schema": F.CHECKLIST_SCHEMA, "countries": [
        {"key": "999", "items": {"template_record": {"mode": "preconfig"}}},
        {"key": "101", "names": [COMPANY_A], "items": {
            "template_record": {"mode": "live", "hit_rate": 0.9}, "package_rows": {"mode": "live"}},
         "combos": [{"policy_type": "定向政策", "offer_type": "赠送时长", "count": 3,
                     "items": {"template_record": {"mode": "preconfig", "agree_rate": 0.5}}},
                    {"policy_type": "公开政策", "offer_type": "赠送时长", "count": 1,
                     "items": {"package_rows": {"mode": "unknown"}}}]}]}
    merged = F.checklist_items(checklist, "101", "定向政策", "赠送时长")
    assert merged == {"template_record": {"mode": "preconfig", "agree_rate": 0.5}, "package_rows": {"mode": "live"}}
    assert F.checklist_items(None, "101", "定向政策", "赠送时长") == {}
    assert F.checklist_items({**checklist, "schema": "qianshu-country-checklist/1"}, "101", "定向政策", "赠送时长") == {}
    item = only(env.make(checklist=checklist).plan(env.export(), "正式", COMPANY_A)).item
    assert item.checklist["template_record"]["mode"] == "preconfig"   # 只做记录，不改变可建判定


def test_history_row_with_empty_company_id_still_selected(env, web):
    """同公司按公司关联判定：最新一条历史的「公司ID」为空，仍被选为照抄来源与节目包来源；公司ID 取最近一条非空值。"""
    env.server.history[0]["c_company_id"] = None
    flow = env.make(web=web.reader())
    item = only(flow.plan(env.export(), "正式", COMPANY_A)).item
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert cells["c_note"] == "模板备注值-1111"           # 照抄来源仍是公司ID为空的 H1
    assert PKG_CUR in cells["c_pkgs"]                      # 节目包也取自 H1
    assert cells["c_company_id"] == "101"                  # 取自 H2（最近一条非空）
    env.server.history[1]["c_company_id"] = None
    # 0.6.4（G686）：历史都没有公司ID时取公司表值，写进自动调整。
    item = only(env.make().plan(env.export(), "正式", COMPANY_A)).item
    assert {c["controlId"]: c["value"] for c in item.controls}["c_company_id"] == "101"
    assert any("公司ID取公司表值" in a for a in item.adjustments)



# ---------------------------------------------------------------- 第一轮审核修复（每项一例）

def test_review1_cross_country_whole_letter_not_built(env):
    """1. 整封出现第二个国家：整封不建。"""
    export = add_named_draft(env.export(), "p2", "合成政策乙", 1)
    result = export["drafts"][1]["field_results"]["country"]
    result["value"] = COMPANY_B
    result["statement"]["value"] = COMPANY_B
    results = env.make().plan(export, "正式", COMPANY_A)
    assert len(results) == 2 and all(isinstance(r, F.Skip) and r.reason == "跨国或国家不明，整封不建" for r in results)


def test_review1_dedupe_covers_normalized_same_name(env):
    """2. 平台已有全角变体「合成政策Ａ」，本条「合成政策A」按 name_key 同名，须查得到。"""
    env.server.existing.append({"rowId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "c_name": "合成政策Ａ"})
    result = only(env.make().plan(env.export(policy_name="合成政策A"), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and "平台已有同名记录" in result.reason


def test_review1_package_read_failure_does_not_fall_back(env):
    """3. 最新一条历史的节目包关联读取 503：本条不建，不回退到更早一条。"""
    env.server.fail_relations = {H1}
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "节目包读取未确认"


def test_review1_tariff_requires_unique_applicable_row(tariff_env):
    """4. 资费按公司、包、计划、单位与开始日所在区间唯一定位；区间不含开始日即不建。"""
    for row in tariff_env.web.tables["tariff"]:
        row.update(f_rate_end=(tariff_env.today - timedelta(days=1)).isoformat() + " 00:00:00")
    result = only(tariff_env.make().plan(tariff_env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and "资费" in result.reason


def test_review1_draft_controls_cannot_be_excluded(tariff_env):
    """5. 声明了 draft 的控件（含优惠扩展字段）出现在 workflow_filled / skip_write 即拒绝装配。"""
    for key in ("workflow_filled", "skip_write"):
        bad = deepcopy(tariff_env.config)
        bad["flow"][key] = ["c_tariff"]
        with pytest.raises(O.Stop, match="清单无效"):
            tariff_env.make(config=bad)


def test_review1_tag_readback_checks_full_name(env):
    """6. 标签回读按（ID, 全名）成对核对：ID 相同但全名不同判不一致。"""
    flow, item = created_item(env)
    env.server.created_relations["c_tags"] = [{"rowId": TAG_ID, "k_tagname": "合成标签_改名"}]
    assert flow.readback(CREATED, item) == F.Mismatch(("用户标签",))
    env.server.created_relations["c_tags"] = [{"rowId": TAG_ID}]
    assert flow.readback(CREATED, item) == F.Mismatch(("用户标签",))


@pytest.mark.parametrize("history", ["configured", "unreadable"])
def test_review1_delete_status_history_hint(env, history, caplog):
    """7.（0.6.4.3 改口径）状态历史曾进入「待配置」：不删；读不到只作提示、照常删除。"""
    flow, item = created_item(env)
    env.server.logs = None if history == "unreadable" else [
        Server.log_entry("", "", "st_new", "新建"), Server.log_entry("st_new", "新建", "st_cfg", "待配置"),
        Server.log_entry("st_cfg", "待配置", "st_new", "新建")]
    with caplog.at_level("WARNING"):
        result = flow.delete_test(CREATED, item.name)
    if history == "configured":
        assert result == F.Failed(F.HISTORY_OTHER)
        assert env.server.counts["delete"] == 0
    else:
        assert result == F.Deleted(CREATED)
        assert env.server.counts["delete"] == 1
        assert "approval_delete_history proven=0 reason=unreadable" in caplog.text


def test_review1_single_company_row_still_checks_code(env):
    """8. company_codes 登记了该公司时，只命中一行也要求代码相等。"""
    env.config["flow"]["company_codes"] = {"合成公司": "ZZ"}
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == F.UNCERTAIN_COMPANY


# ---------------------------------------------------------------- G623 _image 影子标签（第 9 项）

def test_g623_base_and_image_shadow_tag_picks_text_spelling(env):
    """0.6.4（G686）：无 #225 规律时，同时有 X 与 X_image 取与申请写法一致的 X，写进自动调整。"""
    shadow = dict(env.web.tables["tag"][0], rowid="cccccccc-cccc-4ccc-8ccc-cccccccccccc", f_tag_name="合成标签_image")
    env.web.tables["tag"].append(shadow)
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert result.item.tags == ((TAG_ID, "合成标签"),)
    assert any("申请原文写法" in a for a in result.item.adjustments)


def test_g623_base_tag_only_built(env):
    assert [row["f_tag_name"] for row in env.web.tables["tag"]] == ["合成标签"]
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert result.item.tags == ((TAG_ID, "合成标签"),)


def test_g623_image_shadow_only_not_built(env):
    env.web.tables["tag"][0]["f_tag_name"] = "合成标签_image"
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "标签存在 _image 影子版本：需人工选择"



# ---------------------------------------------------------------- 第二轮审核修复

def _unconfirmed(result, how):
    if how == "needs_confirmation":
        result.update(needs_confirmation=True)
        result["statement"]["status"] = "歧义"
    elif how == "empty":
        result.update(value=None, has_value=False)
        result["statement"]["value"] = None
    elif how == "candidates":
        result["statement"]["candidates"] = [COMPANY_A, COMPANY_B]


@pytest.mark.parametrize("how", ["needs_confirmation", "empty", "candidates", "missing"])
def test_review2_unconfirmed_country_whole_letter_not_built(env, how):
    """1. 任一条国家不是「已确定且等于本封」：整封不建。"""
    export = add_named_draft(env.export(), "p2", "合成政策乙", 1)
    if how == "missing":
        del export["drafts"][1]["field_results"]["country"]
    else:
        _unconfirmed(export["drafts"][1]["field_results"]["country"], how)
    results = env.make().plan(export, "正式", COMPANY_A)
    assert len(results) == 2 and all(isinstance(r, F.Skip) and r.reason == "跨国或国家不明，整封不建"
                                     for r in results)


@pytest.mark.parametrize("readable", [True, False])
def test_review2_package_control_absent_reads_relations(env, readable):
    """2. 列表行没带节目包控件：显式读这一条的关联行，读不到即「节目包读取未确认」，不跳到更早一条。"""
    del env.server.history[0]["c_pkgs"]
    if not readable:
        env.server.fail_relations = {H1}
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    if readable:
        assert isinstance(result, F.Buildable), result
        packages = json.loads({c["controlId"]: c["value"] for c in result.item.controls}["c_pkgs"])
        assert json.loads(packages[0][0]["value"])[0]["sid"] == PKG_CUR
    else:
        assert isinstance(result, F.Skip) and result.reason == "节目包读取未确认"


def test_review2_tariff_missing_end_column_not_built(tariff_env):
    """3. 资费行完全没有结束日列：证据不足不建（明确为空才算未截止）。"""
    for row in tariff_env.web.tables["tariff"]:
        del row["f_rate_end"]
    result = only(tariff_env.make().plan(tariff_env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "资费表缺列，无法核对"
    for row in tariff_env.web.tables["tariff"]:
        row["f_rate_end"] = ""
    assert isinstance(only(tariff_env.make().plan(tariff_env.export(), "正式", COMPANY_A)), F.Buildable)


@pytest.mark.parametrize("logs", ["no_status_record", "went_pending"])
def test_review2_delete_history_other_status_blocks(env, logs):
    """4.（0.6.4.3 改口径）没有可识别的状态记录只作提示、照常删除；明确进过「待审批」等别的状态不删。"""
    flow, item = created_item(env)
    entry = Server.log_entry("", "", "st_new", "新建")
    if logs == "no_status_record":
        entry["content"]["logData"] = []
        env.server.logs = [entry]
    else:
        env.server.logs = [entry, Server.log_entry("st_new", "新建", "st_pending", "待审批"),
                           Server.log_entry("st_pending", "待审批", "st_new", "新建")]
    if logs == "no_status_record":
        assert flow.delete_test(CREATED, item.name) == F.Deleted(CREATED)
        assert env.server.counts["delete"] == 1
    else:
        assert flow.delete_test(CREATED, item.name) == F.Failed(F.HISTORY_OTHER)
        assert env.server.counts["delete"] == 0


def test_review2_delete_rereads_before_request(env):
    """4. 读完状态历史、发删除前再回读一次；名称被改即不删。"""
    flow, item = created_item(env)
    env.server.on_logs = lambda: env.server.created.update(c_name="【测试】被人改名")
    result = flow.delete_test(CREATED, item.name)
    assert isinstance(result, F.Failed) and env.server.counts["delete"] == 0


@pytest.mark.parametrize("case", ["no_code_column", "sibling_unregistered", "sibling_registered"])
def test_review2_company_code_and_country_group(env, case):
    """5. 命中行缺 Code 列不建；同一 COUNTRY_ID 下多家公司须在 company_codes 登记且代码一致。"""
    table = env.web.tables["company"]
    if case == "no_code_column":
        del table[0]["f_code"]
    else:
        table.append({"rowid": OTHER_COMPANY, "f_name_cn": "合成别公司", "f_code": "BB", "f_id": "202",
                      "f_country": "C1"})
    if case == "sibling_registered":
        env.config["flow"]["company_codes"] = {"合成公司": "AA"}
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    if case == "sibling_registered":
        assert isinstance(result, F.Buildable), result
    elif case == "sibling_unregistered":
        # 0.6.4（G686）：同国多家、未登记代码时按公司表精确命中的一家取值，写进自动调整。
        assert isinstance(result, F.Buildable), result
        assert any("同国多家公司" in a for a in result.item.adjustments)
    else:
        assert isinstance(result, F.Skip) and result.reason == F.UNCERTAIN_COMPANY


def test_review2_dedupe_alnum_name_buildable(env):
    """6. 纯字母数字的名称照常查重、可建。"""
    result = only(env.make().plan(env.export(policy_name="ABC123"), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result


def test_review2_dedupe_fullwidth_alnum_blocked(env):
    """6. 平台已有全角「ＡＢＣ１２３」，本条半角「ABC123」按归一同名拦下；反向亦然。"""
    env.server.existing.append({"rowId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", "c_name": "ＡＢＣ１２３"})
    result = only(env.make().plan(env.export(policy_name="ABC123"), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "平台已有同名记录，未建单"
    env.server.existing[0]["c_name"] = "ABC123"
    result = only(env.make().plan(env.export(policy_name="ＡＢＣ１２３"), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "平台已有同名记录，未建单"


def test_review2_image_shadow_found_by_exact_query(env):
    """7. 关键词搜索不带出影子标签时，单独精确查一次「全名_image」仍能查到；按 #225 规律选 image。"""
    env.web.keyword_exact = True
    env.web.tables["tag"].append(dict(env.web.tables["tag"][0], rowid="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                                      f_tag_name="合成标签_image"))
    rules = {"schema": "qianshu-shadow-tags/3", "companies": {COMPANY_ID: {"pick": "image"}}}
    result = only(env.make(shadow_tags=rules).plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert result.item.tags == (("cccccccc-cccc-4ccc-8ccc-cccccccccccc", "合成标签_image"),)



# ---------------------------------------------------------------- 第三轮（收敛轮）审核修复

def test_review3_country_candidates_key_required(env):
    """1. 陈述缺 candidates 键：整封不建；只有键在且为空列表才放行。"""
    export = add_named_draft(env.export(), "p2", "合成政策乙", 1)
    del export["drafts"][1]["field_results"]["country"]["statement"]["candidates"]
    results = env.make().plan(export, "正式", COMPANY_A)
    assert len(results) == 2 and all(isinstance(r, F.Skip) and r.reason == "跨国或国家不明，整封不建"
                                     for r in results)


@pytest.mark.parametrize("logs", ["no_creation", "empty"])
def test_review3_delete_history_missing_creation_still_deletes(env, logs, caplog):
    """2.（0.6.4.3 改口径）缺「空 → 新建」创建记录或历史为空（明道云日志延迟）：三项一致照常删除，只记提示。"""
    flow, item = created_item(env)
    env.server.logs = [] if logs == "empty" else [Server.log_entry("st_new", "新建", "st_new", "新建")]
    with caplog.at_level("WARNING"):
        assert flow.delete_test(CREATED, item.name) == F.Deleted(CREATED)
    assert env.server.counts["delete"] == 1
    code = "incomplete" if logs == "empty" else "no_creation"
    assert f"approval_delete_history proven=0 reason={code}" in caplog.text


def test_review3_no_web_client_whole_batch_not_built(env):
    """3. 没有网页只读客户端：整批不建。"""
    export = add_named_draft(env.export(), "p2", "合成政策乙", 1)
    results = env.make(web=None).plan(export, "正式", COMPANY_A)
    assert len(results) == 2 and all(isinstance(r, F.Skip) and r.reason == "网页只读客户端不可用" for r in results)


def test_review3_company_and_tag_queries_use_column_filters(env):
    """4. 同国公司按 country_id 列、标签按名称列（基础名与 _image 各一次）做 filterControls 精确等于筛选。"""
    assert isinstance(only(env.make().plan(env.export(), "正式", COMPANY_A)), F.Buildable)
    filters = [(f["controlId"], tuple(f["values"]), f["filterType"], b["keyWords"])
               for b in env.web.bodies for f in b["filterControls"]]
    assert ("f_country", ("C1",), 2, "") in filters
    assert ("f_tag_name", ("合成标签",), 2, "") in filters
    assert ("f_tag_name", ("合成标签_image",), 2, "") in filters


def test_review3_tariff_requires_version_column(tariff_env):
    """5. 资费响应没有版本列：缺列不建。"""
    for row in tariff_env.web.tables["tariff"]:
        del row["f_ver"]
    result = only(tariff_env.make().plan(tariff_env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "资费表缺列，无法核对"


@pytest.mark.parametrize("dates", ["readable", "unreadable"])
def test_review3_same_tag_existing_policy_not_built(env, dates):
    """6. 同公司已有政策关联同一标签：不建，带回现有政策记录 ID 与起止日期（G626，读不到留空）。"""
    env.server.tags[H1] = [{"rowId": TAG_ID, "k_tagname": "合成标签"}]
    if dates == "unreadable":
        del env.server.history[0]["c_start"]
        env.server.history[0]["c_end"] = 123
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "平台已有同标签政策：需人工确认是否重复"
    expected = ("2026-01-01", "2026-01-02") if dates == "readable" else (None, None)
    assert result.existing == ((H1, *expected),)


def test_review3_same_tag_query_failure_not_built(env):
    """6. 同标签查重读不到（080 起为带标签关联筛选的列表读取失败）：不建。"""
    env.server.fail_filters = {"c_tags"}
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "同标签查重未确认，未建单"


def test_review3_package_null_value_reads_relations(env):
    """7. 节目包控件值为 null：按「没带回」显式读关联行，不跳到更早一条。"""
    env.server.history[0]["c_pkgs"] = None
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert PKG_CUR in {c["controlId"]: c["value"] for c in result.item.controls}["c_pkgs"]



# ---------------------------------------------------------------- 收敛复核（第四轮）

def test_review4_delete_creation_not_strictly_earliest_only_hint(env):
    """1.（0.6.4.3 改口径）创建记录与其他「新建」改动同一时刻：只作提示，照常删除。"""
    flow, item = created_item(env)
    env.server.logs = [Server.log_entry("", "", "st_new", "新建"), Server.log_entry("st_new", "新建", "st_new", "新建")]
    assert flow.delete_test(CREATED, item.name) == F.Deleted(CREATED)
    assert env.server.counts["delete"] == 1


@pytest.mark.parametrize("readable", [True, False])
def test_review4_history_company_relation_null_read_explicitly(env, readable):
    """2. 历史政策公司关联为 null：080 起按公司关联筛选直接查（不逐行读）；筛选结果与单元格矛盾即不建。"""
    env.server.history[0]["c_company"] = None
    if not readable:
        env.server.list_override = {"c_company": 0}
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    if readable:
        assert isinstance(result, F.Buildable), result
        assert {c["controlId"]: c["value"] for c in result.item.controls}["c_note"] == "模板备注值-1111"
    else:
        assert isinstance(result, F.Skip) and result.reason == "历史政策公司关联读取未确认"


@pytest.mark.parametrize("mode", ["演练", "测试"])
def test_review4_same_tag_not_blocking_in_drill_and_test(env, mode):
    """3. 演练、测试档同标签命中不拦截，带回 existing_same_tag；正式档照旧拦截。"""
    env.server.tags[H1] = [{"rowId": TAG_ID, "k_tagname": "合成标签"}]
    result = only(env.make().plan(env.export(), mode, COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert result.existing_same_tag == ((H1, "2026-01-01", "2026-01-02"),)
    formal = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(formal, F.Skip) and formal.existing == result.existing_same_tag


def test_review4_company_and_tariff_first_query_use_column_filters(tariff_env):
    """4. 公司按 Name_CN / Code、资费按包名列精确筛选，所有网页请求 keyWords 为空。"""
    assert isinstance(only(tariff_env.make().plan(tariff_env.export(), "正式", COMPANY_A)), F.Buildable)
    bodies = tariff_env.web.bodies
    filters = {(f["controlId"], tuple(f["values"])) for b in bodies for f in b["filterControls"]}
    assert {("f_name_cn", (COMPANY_A,)), ("f_code", (COMPANY_A,)), ("f_pkg", ("合成当前包",))} <= filters
    assert all(b["keyWords"] == "" and b["filterControls"] for b in bodies)


def test_s14_history_and_template_exclude_new_status_records(env):
    """S-1-4 第 7 项（#225 清单）：照抄来源与节目包复用排除状态仍是「新建」的历史政策；同标签查重仍看得到它。"""
    env.server.history[0]["c_status"] = [{"key": "st_new", "value": "新建"}]
    env.server.history[1]["c_benefit_type"] = [{"key": "k2", "value": "赠送时长"}]
    item = built(env)
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert cells["c_note"] == "模板备注值-1212"
    assert OLD_CUR in cells["c_pkgs"] and PKG_CUR not in cells["c_pkgs"]
    env.server.tags[H1] = [{"rowId": TAG_ID, "k_tagname": "合成标签"}]
    formal = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(formal, F.Skip) and formal.reason == F.SAME_TAG


# ---------------------------------------------------------------- S-1-4 补：自动调整随条目带回（6.5、R7）

def test_s14_unstated_mutual_exclusion_adjustment_kept_on_item(env):
    """申请正文没写互斥组（默认规则填「是」）：Flow 须把 create_order 给出的「互斥组按默认填是」带回条目，供群汇报列出。"""
    export = env.export()
    draft = export["drafts"][0]
    result = draft["field_results"]["maintain_mutual_exclusion_group"]
    result.update(source="默认规则", evidence=[])
    result["statement"].update(status="原文未写", evidence=[], value=None)
    draft["maintain_mutual_exclusion_group"]["evidence"] = []
    item = built(env, export=export)
    assert "互斥组按默认填是" in item.adjustments
    assert json.loads(next(c["value"] for c in item.controls if c["controlId"] == "c_maintain_mutual_exclusion_group")) \
        == ["opt_mutex_yes"]


def test_s14_stated_mutual_exclusion_has_no_default_adjustment(env):
    assert "互斥组按默认填是" not in built(env).adjustments


# ---------------------------------------------------------------- S-1-4 审核 #1 #2：标签日期带回、测试单先定日期再现查

def test_s14r_test_mode_tariff_checked_on_shifted_start(tariff_env):
    """原开始日资费有效、平移后的开始日已失效：先换成最终日期再查资费，本条不建。"""
    today = tariff_env.today
    for row in tariff_env.web.tables["tariff"]:
        row.update(f_rate_end=(today + timedelta(days=2)).isoformat() + " 00:00:00")
    flow = tariff_env.make()
    assert isinstance(only(flow.plan(tariff_env.export(), "测试", COMPANY_A)), F.Buildable)   # 原日期有效
    seen = []

    def shift(index, start, end):
        seen.append((index, start, end))
        return (today + timedelta(days=10)).isoformat(), (today + timedelta(days=13)).isoformat()

    flow = tariff_env.make()
    flow.shift_dates = shift
    result = only(flow.plan(tariff_env.export(), "测试", COMPANY_A))
    assert seen == [(0, (today + timedelta(days=1)).isoformat(), (today + timedelta(days=4)).isoformat())]
    assert isinstance(result, F.Skip) and "资费" in result.reason


def test_s14r_test_mode_shifted_dates_are_written(env):
    today = env.today
    start, end = (today + timedelta(days=10)).isoformat(), (today + timedelta(days=13)).isoformat()
    flow = env.make()
    flow.shift_dates = lambda i, s, e: (start, end)
    item = only(flow.plan(env.export(), "测试", COMPANY_A)).item
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert (item.values["start_date"], item.values["end_date"]) == (start, end)
    assert start in cells["c_start"] and end in cells["c_end"]


def test_s14r_web_tags_return_tag_end_dates(env, web):
    result = web_plan(env, web)
    assert isinstance(result, F.Buildable), result
    assert result.item.tag_ends and all(len(end) == 10 for _, end in result.item.tag_ends)


@pytest.mark.parametrize("cell", [
    [{"key": "st_new", "value": "新建（运营中心）"}],      # key 映射为新建，显示文本带部门后缀
    [{"key": "st_unknown", "value": "未登记状态"}],         # 解码不了
    None,                                                    # 状态缺失
    [{"key": "st_cfg", "value": "待配置"}],                  # 尚未配置
    [{"key": "st_done", "value": "待审批"}],                 # key 与文本映射冲突
])
def test_s14r_history_source_requires_positive_configured_status(env, cell):
    """审核 #3：最新一条历史政策状态不是正面确认的「已配置」时，不作照抄 / 节目包来源，改取下一条。"""
    if cell is None:
        env.server.history[0].pop("c_status")
    else:
        env.server.history[0]["c_status"] = cell
    env.server.history[1]["c_benefit_type"] = [{"key": "k2", "value": "赠送时长"}]
    item = built(env)
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert cells["c_note"] == "模板备注值-1212"
    assert OLD_CUR in cells["c_pkgs"] and PKG_CUR not in cells["c_pkgs"]


# ---------------------------------------------------------------- S-1-4 审核 #5：登录态过期

def test_s14r_relogin_once_per_expiry_then_stops(web):
    """401 后重登一次成功；之后再次失效可再重登一次；重登后仍 401 即停，不做第二次。"""
    web.valid = {"tok-new-bbbbbbbbbbbb"}
    reader = web.reader()
    assert len(reader.rows("tag", "合成标签")) == 1 and web.relogins == 1   # 刷新一次成功
    web.valid = set()
    with pytest.raises(W.LoginExpired):
        reader.rows("tag", "合成标签")
    assert web.relogins == 2                                                 # 新一次失效：再重登一次，仍 401 即停
    with pytest.raises(W.LoginExpired):
        reader.rows("tag", "合成标签")
    assert web.relogins == 2                                                 # 不做第二次


def test_s14r_flow_ready_reports_login_state(env, web):
    flow = env.make(web=web.reader())
    assert flow.ready() is True
    web.valid = set()
    assert env.make(web=web.reader()).ready() is False


def test_s14r_create_reads_session_at_send_time(env):
    """审核 #5a：会话不在启动时固定；启动后换了会话文件，建单请求带新会话（合成连接断言 Authorization）。"""
    current = ["zq-sens-old-bbbbbbbbbbbbbbbbbbbbbbbbbbbb"]
    flow = env.make()
    flow.login = lambda: current[0]
    item = flow.bind_approval(built(env), "https://feishu.cn/docx/Synthetic1")
    current[0] = LOGIN
    assert flow.create(item) == F.Created(CREATED)


# ---------------------------------------------------------------- 0.6.3 F1 / F3（Trace #221）

def test_064_no_combination_gate_in_any_mode(env):
    """0.6.4（G673）：已验证组合清单取消，演练 / 测试 / 正式档都不因组合未登记而拦。"""
    env.config["flow"]["verified_combinations"] = []
    for mode in ("演练", "测试", "正式"):
        result = only(env.make().plan(env.export(), mode, COMPANY_A))
        assert isinstance(result, F.Buildable), (mode, getattr(result, "reason", None))


def test_063_web_tag_r8_reasons_carry_r8(env, web):
    web.tables["tag"][0]["f_tag_end"] = ""
    assert web_plan(env, web).reason == F.R8_TAG_END_UNKNOWN == "R8 标签结束日期查不到"
    web.tables["tag"][0]["f_tag_end"] = env.today.isoformat()
    assert web_plan(env, web).reason == F.R8_TAG_END_EARLIER == "R8 标签结束日期早于政策结束"


# ---------------------------------------------------------------- 0.6.4 模型补全（Trace #221，G673）

def _model_filled(export, name, value):
    from qianshu.approval.fill import model_fill_row
    model_fill_row(export["drafts"][0], name, value, "合成依据")
    return export


def test_064_model_filled_field_passes_order_evidence(env):
    """模型补全的字段没有原文引文，order_evidence 认「模型补全」来源；其余门禁照查。"""
    item = built(env, export=_model_filled(env.export(), "gift_days", 7))
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert item.values["gift_days"] == 7 and cells["c_gift"] == "7"
    # 原文来源但无引文的同一字段仍被拦（不是放宽了证据核对本身）。
    export = env.export()
    export["drafts"][0]["field_results"]["gift_days"]["evidence"] = []
    assert "缺少可核证据" in only(env.make().plan(export, "正式", COMPANY_A)).reason


def test_064_model_filled_mutex_no_still_blocked_by_r7(env):
    result = only(env.make().plan(_model_filled(env.export(), "maintain_mutual_exclusion_group", "否"), "正式",
                                  COMPANY_A))
    assert isinstance(result, F.Skip) and "互斥组须为是" in result.reason


def test_064_model_filled_name_still_deduped(env):
    export = _model_filled(env.export(), "gift_days", 7)
    flow = env.make()
    hits = flow._api
    flow._api = lambda client: type("A", (), {"__getattr__": lambda self, n: getattr(hits(client), n),
                                              "find": lambda self, v, **k: ["dup-row"]})()
    result = only(flow.plan(export, "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and "平台已有同名记录" in result.reason


def test_064_history_values_from_latest_same_type_done(env):
    flow = env.make(checklist={"schema": F.CHECKLIST_SCHEMA, "countries": [
        {"key": "101", "items": {"cancel_on_downgrade": {"default": "否"}}}]})
    history, defaults = flow.history_values(env.export(), 0, COMPANY_A,
                                            ("cancel_on_downgrade", "user_scope", "packages"))
    assert history == {"cancel_on_downgrade": "历史", "user_scope": "历史用户范围"}
    assert defaults == {"cancel_on_downgrade": {"default": "否"}}
    assert env.server.counts["write"] == 0


def test_064_two_rounds_of_401_each_round_relogins_once(env, web):
    """0.6.4：每轮 ready 复位重登标志；连续两轮 401（重登失败），每轮各尝试一次，不因前一轮失败永久不再重登。"""
    web.valid = set()
    flow = env.make(web=web.reader())
    assert flow.ready() is False and web.relogins == 1
    assert flow.ready() is False and web.relogins == 2
    web.valid = {"tok-new-bbbbbbbbbbbb"}
    assert flow.ready() is True          # 会话恢复后照常可用


# ---------------------------------------------------------------- 0.6.4 G686/G687：放宽门槛（选定 + 自动调整写明依据）

SHADOW_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def _add_shadow(env):
    env.web.tables["tag"].append(dict(env.web.tables["tag"][0], rowid=SHADOW_ID, f_tag_name="合成标签_image"))


def test_g686_shadow_rule_picks_image(env):
    _add_shadow(env)
    rules = {"schema": "qianshu-shadow-tags/3", "companies": {COMPANY_ID: {"pick": "image"}}}
    result = only(env.make(shadow_tags=rules).plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert result.item.tags == ((SHADOW_ID, "合成标签_image"),)
    assert any("#225 影子标签规律" in a for a in result.item.adjustments)


def test_g686_shadow_rule_image_only_without_rule_still_manual(env):
    """反例：只有 X_image、申请写 X、无规律可依：仍交人工。"""
    env.web.tables["tag"][0]["f_tag_name"] = "合成标签_image"
    rules = {"schema": "qianshu-shadow-tags/3", "companies": {COMPANY_ID: {"pick": None}}}
    result = only(env.make(shadow_tags=rules).plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == "标签存在 _image 影子版本：需人工选择"


def test_g686_shadow_rule_bad_schema_ignored():
    assert F.shadow_pick({"schema": "other", "companies": {"x": {"pick": "image"}}}, "x") is None
    assert F.shadow_pick({"schema": "qianshu-shadow-tags/3", "companies": {"X": {"pick": "image"}}}, "x") == "image"


def test_g686_duplicate_tag_takes_latest(env):
    row = env.web.tables["tag"][0]
    env.web.tables["tag"].append(dict(row, rowid=SHADOW_ID, ctime="2099-01-01 00:00:00"))
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert result.item.tags == ((SHADOW_ID, "合成标签"),)
    assert any("取创建时间最新一条" in a for a in result.item.adjustments)


def test_g686_duplicate_tag_r8_still_checked(env):
    """反例：选出的最新同名标签结束日期早于政策结束：R8 照样拦下。"""
    row = env.web.tables["tag"][0]
    env.web.tables["tag"].append(dict(row, rowid=SHADOW_ID, ctime="2099-01-01 00:00:00", f_tag_end="2000-01-01"))
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and F.R8_TAG_END_EARLIER in result.reason


def test_g686_history_tie_takes_latest(env):
    server = env.server
    server.history[1].update(c_benefit_type=[{"key": "k2", "value": "赠送时长"}],
                             _createdAt=server.history[0]["_createdAt"])
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert "历史政策多条并列，取最新一条为照抄来源" in result.item.adjustments


def test_g686_history_no_tie_no_note(env):
    """反例：创建时间不并列时不写这条调整。"""
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert not any("并列" in a for a in result.item.adjustments)


def test_g686_company_id_conflict_uses_table(env):
    env.server.history[1]["c_company_id"] = "202"
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert {c["controlId"]: c["value"] for c in result.item.controls}["c_company_id"] == "101"
    assert any("公司ID取公司表值" in a for a in result.item.adjustments)


def test_g686_company_id_consistent_no_note(env):
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert not any("公司ID" in a for a in result.item.adjustments)


def test_g686_company_same_name_two_rows_still_manual(env):
    """反例：公司表两行中文名都等于解析所得公司，仍定位不了：交人工。"""
    env.web.tables["company"].append({"rowid": OTHER_COMPANY, "f_name_cn": COMPANY_A, "f_code": "AB", "f_id": "202"})
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and result.reason == F.UNCERTAIN_COMPANY


def test_g686_company_code_hit_disambiguated_by_name(env):
    """正例：按代码与中文名各命中一家，取中文名等于解析所得公司的一家。"""
    env.web.tables["company"].append({"rowid": OTHER_COMPANY, "f_name_cn": "合成别公司", "f_code": COMPANY_A,
                                      "f_id": "202", "f_country": "C9"})
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert any("中文名定位" in a for a in result.item.adjustments)


def test_g686_tariff_without_company_column_unique(tariff_env):
    env = tariff_env
    rows = env.web.tables["tariff"]
    rows[:] = [rows[0]]
    del rows[0]["f_rate_company"]
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Buildable), result
    assert "资费按包名与国家匹配（资费表无公司关联列）" in result.item.adjustments


def test_g686_tariff_without_company_column_not_unique(tariff_env):
    """反例：无公司关联列时两行都匹配：不唯一，交人工。"""
    env = tariff_env
    for row in env.web.tables["tariff"]:
        del row["f_rate_company"]
    result = only(env.make().plan(env.export(), "正式", COMPANY_A))
    assert isinstance(result, F.Skip) and "本条资费行查不到或不唯一" in result.reason


# ---------------------------------------------------------------- 0.6.4.1（G690）测试档平移后按 R8 截至标签结束日

def _shifted_web_plan(env, web, mode, start_days, end_days):
    start, end = ((env.today + timedelta(days=d)).isoformat() for d in (start_days, end_days))
    flow = env.make(web=web.reader())
    flow.shift_dates = lambda i, s, e: (start, end)
    return only(flow.plan(env.export(), mode, COMPANY_A))


def test_g690_test_mode_caps_end_to_tag_end(env, web):
    cap = (env.today + timedelta(days=30)).isoformat()      # Web 合成标签结束日
    result = _shifted_web_plan(env, web, "测试", 0, 60)
    assert isinstance(result, F.Buildable), result
    item = result.item
    cells = {c["controlId"]: c["value"] for c in item.controls}
    assert item.values["end_date"] == cap and cap in cells["c_end"]   # 写入值与回读期望同源（item.controls）
    assert f"测试档平移后按 R8 截至标签结束日 {cap}" in item.adjustments
    from qianshu.approval.adapters import _recheck_r8
    assert _recheck_r8(item) is None


def test_g690_test_mode_no_cap_when_within_tag_end(env, web):
    result = _shifted_web_plan(env, web, "测试", 0, 10)
    assert isinstance(result, F.Buildable), result
    assert result.item.values["end_date"] == (env.today + timedelta(days=10)).isoformat()
    assert not any("截至标签结束日" in a for a in result.item.adjustments)


def test_g690_test_mode_expired_tag_not_built(env, web):
    web.tables["tag"][0]["f_tag_end"] = (env.today - timedelta(days=1)).isoformat() + " 00:00:00"
    result = _shifted_web_plan(env, web, "测试", 0, 60)
    assert isinstance(result, F.Skip) and result.reason == F.TEST_TAG_EXPIRED == "测试档：标签已过期"


def test_g690_live_mode_still_r8(env, web):
    # 正式档不平移（草稿结束日为今天 + 4）；标签结束日早于它时照旧按 R8 拦下，不截断。
    web.tables["tag"][0]["f_tag_end"] = (env.today + timedelta(days=2)).isoformat() + " 00:00:00"
    result = _shifted_web_plan(env, web, "正式", 0, 60)
    assert isinstance(result, F.Skip) and result.reason == F.R8_TAG_END_EARLIER


# ---------------------------------------------------------------- 0.9.0（#270 S-1-1）多包展开的历史依据（只读）

H3 = "13131313-1313-4313-8313-131313131313"   # 同公司更早一条同类型「配置完成」历史政策


def _named_packages(env, names_by_row):
    """子表行的当前包名按历史政策取（虚构包名）；受赠包为 <当前包>_copy。"""
    def rows(row):
        return [{"rowId": f"{PKG_ROW[:-2]}{i:02d}", "k_cur": [{"sid": PKG_CUR, "name": name}],
                 "k_gift": [{"sid": PKG_GIFT, "name": name + "_copy"}], "k_price": "3.00"}
                for i, name in enumerate(names_by_row.get(row["rowId"], ["合成当前包"]))]
    env.server.package_rows = rows


def test_090_history_packages_reads_latest_same_type_done(env):
    _named_packages(env, {H1: ["XA_Alpha", "XA_Beta"]})
    found = env.make().history_packages(env.export(), 0, COMPANY_A)
    assert found == [{"current_package": "XA_Alpha", "gift_package": "XA_Alpha_copy"},
                     {"current_package": "XA_Beta", "gift_package": "XA_Beta_copy"}]
    assert env.server.counts == {"create": 0, "delete": 0, "write": 0}


def test_090_history_packages_ignores_policies_created_on_or_after_decision_day(env):
    """判定日（演练为同意回复日）当天及以后创建的政策不作依据，取判定日之前最近一条。"""
    older = dict(env.server.history[0], rowId=H3, _createdAt="2026-11-01 10:00:00", c_name="历史政策更早")
    env.server.history.append(older)
    env.server.tags[H3] = []
    _named_packages(env, {H1: ["XA_After"], H3: ["XA_Before"]})
    flow = env.make()
    assert [r["current_package"] for r in flow.history_packages(env.export(), 0, COMPANY_A)] == ["XA_After"]
    on_day = flow.history_packages(env.export(), 0, COMPANY_A, date(2026, 11, 30))   # H1 当天创建
    assert [r["current_package"] for r in on_day] == ["XA_Before"]
    assert flow.history_packages(env.export(), 0, COMPANY_A, date(2026, 11, 1)) is None   # 之前没有同类型政策
    assert env.server.counts["write"] == 0


def test_090_history_packages_drops_special_packages(env):
    _named_packages(env, {H1: ["XA_Alpha", "XA_Free_Trial", "XA-temp-pack", "XA_临时包", "XA_Beta"]})
    found = env.make().history_packages(env.export(), 0, COMPANY_A)
    assert [r["current_package"] for r in found] == ["XA_Alpha", "XA_Beta"]


def test_090_history_packages_all_special_is_none(env):
    _named_packages(env, {H1: ["XA_Free"]})
    assert env.make().history_packages(env.export(), 0, COMPANY_A) is None


@pytest.mark.parametrize("name, special", [
    ("XA_Free", True), ("XA free trial", True), ("XA-Temp", True), ("XA_体验包", True), ("XA_TestPack", False),
    ("XA_Alpha", False), ("XA_Freedom", False), ("XA_Temple", False), ("XA_Global", False),
])
def test_090_special_package_naming_rule(name, special):
    assert F.special_package(name) is special


# ---------------------------------------------------------------- S-1-3（G740）历史依据带出创建日期与平台口径

def test_s13_history_packages_carries_created_day_and_scope(env):
    older = dict(env.server.history[0], rowId=H3, _createdAt="2026-11-01 10:00:00", c_name="历史政策更早")
    env.server.history.append(older)
    env.server.tags[H3] = []
    _named_packages(env, {H1: ["XA_Alpha", "XB_Alpha"], H3: ["XA_Before"]})
    flow = env.make()
    latest = flow.history_packages(env.export(), 0, COMPANY_A)
    assert isinstance(latest, F.HistoryRows) and latest.scope == "多平台"
    assert latest.created == flow.history_packages(env.export(), 0, COMPANY_A).created
    earlier = flow.history_packages(env.export(), 0, COMPANY_A, date(2026, 11, 30))
    # 平台时间 2026-11-01 10:00（东八区）= UTC 2026-11-01 02:00，到日。
    assert earlier.created == "2026-11-01" and earlier.scope == "单平台"
    assert [r["current_package"] for r in earlier] == ["XA_Before"]
    assert env.server.counts == {"create": 0, "delete": 0, "write": 0}


@pytest.mark.parametrize("names, scope", [
    (["XA_A", "XA_B"], "单平台"), (["XA_A", "XB_A"], "多平台"), (["XA_A", "NoPrefix"], None), ([], None),
])
def test_s13_platform_scope(names, scope):
    assert F.platform_scope(names) == scope
