"""Trace #12 X5 单条测试单，审批后建单，经官方接口回读与清理。"""

import argparse
import fcntl
import hashlib
import http.client
import json
import logging
import os
import re
import ssl
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from dotenv import dotenv_values
from pydantic import TypeAdapter

from qianshu.config import CONFIG_KEYS, LOGGABLE_CONFIG_KEYS
from qianshu.draft import DraftField, OfferPolicyDraft, PolicyDraft
from qianshu.mingdao.offer_fields import WEB_TYPES, web_value
from qianshu.parse import _normalized_value, _read_options
from qianshu.parse.benefits import (
    ADJUSTMENT_HINTS, BenefitCatalog, OFFER_FIELD_LABELS, TARGET_NORMALIZED_HINT, _CHOICES, benefit_applicability,
    benefit_field_format, catalog_package, duration_days, load_benefit_catalog, tariff_amount,
)
from qianshu.parse.names import is_title_like, tag_policy_name
from qianshu.parse.package_aliases import normalize_package_name
from qianshu.parse.packages import ALIAS_HINT, EXPANDED_HINT, NORMALIZED_HINT, ROWS_HINT, _PARALLEL, _PLATFORM_SPLIT
from qianshu.parse.evidence import Sources, intersect
from qianshu.parse.names import _tag_boundary
from qianshu.parse.package_levels import copy_for, decode_package_levels, unique_offer
from qianshu.parse.scope import company_mentioned
from qianshu.parse.protocol import Duration, SourceBlock, Span
from qianshu.pipeline import _CardRedaction
from qianshu.validate import effective_start_date
from qianshu.feishu.cards import mention
from qianshu.feishu.sdk import ApprovalClosed, CheckedHTTPTransport, FeishuService, _Transport
from qianshu.feishu.settings import Settings, Window
from qianshu.logs import setup_logging

_PREFIX = "【测试】"
_NEW = "新建"
_PENDING = "待审批"
_PLATFORM_TZ = timezone(timedelta(hours=8))
_LIMIT = 8 * 1024 * 1024
_CONNECT_TIMEOUT = 10
_READ_TIMEOUT = 30
_STABILITY_INTERVAL = 5
_STABILITY_TIMEOUT = 120
_OFFICIAL_METADATA = frozenset({"_id", "rowId", "_createdAt", "_updatedAt", "_createdBy", "_owner"})
_CREATE_HOST = "www.mingdao.com"
_CREATE_PATH = "/api/Worksheet/AddWorksheetRow"
_EVIDENCE = (
    "owner_approval", "readiness_confirmation",
    "trace_decision", "comparison_report", "same_country_count_evidence", "owner_login_confirmation",
)
_VARIABLE = (
    "policy_name", "start_date", "end_date", "recharge_days", "gift_days", "user_scope",
)
_TEMPLATE_CHECKS = ("user_tags", "packages", "approval_url", "company", "maintain_mutual_exclusion_group")
_LOG_PAGE_SIZE = 50
_RELATION_PAGE_SIZE = 50
_DRAFT_FIELDS = {field.name for field in fields(PolicyDraft)}
_ORDER_FIELDS = {field.name for field in fields(OfferPolicyDraft)}
_SELECT = {9, 10, 11}
_ARRAY = _SELECT | {26, 29, 34}


class Stop(RuntimeError):
    """只承载固定原因与私有配置批准的字段名。"""


def manual_review_card(text):
    return {"header": {"title": {"tag": "plain_text", "content": "建单需人工核对"}},
            "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": text}}]}


class UnverifiedCombination(Stop):
    def card(self):
        return manual_review_card(str(self))


def require_verified_combination(snapshot, policy, benefit):
    """#154 在展示与交接前均读取当前快照，守望者登记真实回读一致的组合。"""
    pairs = snapshot.get("verified_combinations") if isinstance(snapshot, dict) else None
    require(isinstance(pairs, list) and all(isinstance(pair, list) and len(pair) == 2
            and all(receipt(item) for item in pair) for pair in pairs)
            and [policy, benefit] in pairs, "该类型尚未经真实回读验证", UnverifiedCombination)


@dataclass(frozen=True)
class TrialRegistration:
    """由 #154 从当次私有授权构造。此接口仅消耗一次资格，删除另验 X7。"""
    registration: str
    owner_receipt: str
    test_name: str
    policy: str
    benefit: str
    expires: str

    def close(self, directory):
        """门禁失败或窗口到期时，调用方须持久关闭同一登记。"""
        require(receipt(self.registration), "缺少一次性登记编号")
        require_private_directory(directory, "一次性测试登记目录权限无效")
        path = directory / ("trial-closed-" + digest(self.registration.encode()) + ".json")
        try:
            exclusive(path, {"registration": self.registration})
        except FileExistsError:
            return False
        return True

    def consume(self, directory, name, policy, benefit, now):
        require(self.close(directory), "一次性测试登记已关闭")
        require(receipt(self.owner_receipt) and receipt(name) and name == self.test_name and name.startswith(_PREFIX)
                and (policy, benefit) == (self.policy, self.benefit)
                and receipt(policy) and receipt(benefit) and now < utc(self.expires).timestamp(),
                "当次测试授权不符或已过期")


class CredentialConflict(Stop):
    """发卡前命中凭据门禁，须公告转人工。"""


_UNKNOWN_NOTICE = "建单结果未知，已冻结清理，需人工核对官方回读和私有台账"
_UNKNOWN_STOP = "建单结果未知，需人工对账"
_LOCAL_CONFLICT = "E-CRED-STOP"
_MANUAL_NOTICE = "未建单（凭据冲突），转人工处理"
_outlet = ContextVar("create_order_outlet", default=None)


def owner_label(owner):
    """出口拦截日志用的凭据类别：只给键名或类别，不含值（令牌、cookie 的登记键里带值或路径）。"""
    if isinstance(owner, str):
        return owner
    if isinstance(owner, tuple) and owner and isinstance(owner[0], str):
        if owner[0] in ("setting", "handoff") and len(owner) == 3 and isinstance(owner[2], str):
            return owner[0] + ":" + owner[2]
        return owner[0]
    return "other"


class OutletConflict(CredentialConflict):
    def __init__(self, owners=()):
        super().__init__(_LOCAL_CONFLICT)
        self.labels = tuple(sorted({owner_label(owner) for owner in owners}))


class Outlet:
    def __init__(self):
        self.fragments = {}
        self.credentials = {}
        self.conflict = False
        self.configuration_checked = False
        self.unknown_reentry = False
        self.unknown_notice_attempted = False
        self.started = False

    def require_clear(self):
        if self.conflict:
            raise OutletConflict()

    def configure(self, credentials):
        self.credentials.update(credentials)
        for owner, value in credentials.items():
            for fragment in credential_fragments((value, value.strip()), 8):
                self.fragments.setdefault(fragment, set()).add(owner)

    def check(self, value, owner=None):
        if isinstance(value, dict):
            for key, item in value.items():
                self.check(key)
                self.check(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                self.check(item)
        else:
            text = value.decode("utf-8", "surrogateescape") if isinstance(value, bytes) else str(value)
            own_value = self.credentials.get(owner)
            spans = [(0, len(text), owner)] if own_value and text in (own_value, own_value.strip()) else []
            self.check_text(text, spans)

    def check_text(self, text, spans=()):
        for index in range(len(text) - 7):
            owners = self.fragments.get(text[index:index + 8])
            hit = owners and owners.difference(
                owner for start, end, owner in spans if start <= index and index + 8 <= end
            )
            if hit:
                self.conflict = True
                raise OutletConflict(hit)

    def credential_span(self, value, owner, start):
        credential = self.credentials.get(owner)
        if credential and value in (credential, credential.strip()):
            return [(start, start + len(value), owner)]
        return []

    def check_http(self, request, *, headers=None, fields=None, chat_path=False):
        """检查同一个待发送请求。豁免区间绑定到指定字段和值。"""
        self.check(request.method)
        url = str(request.url)
        spans = []
        if chat_path:
            prefix = str(request.url.copy_with(path="/open-apis/im/v1/chats/", query=None))
            chat = self.credentials.get("FEISHU_CHAT_ID", "")
            if url.startswith(prefix + chat + "/members?"):
                spans = self.credential_span(chat, "FEISHU_CHAT_ID", len(prefix))
        self.check_text(url, spans)
        # HTTP/1.1 先发送 Host；整块检查同时覆盖行内及跨行的片段。
        lines = []
        spans = []
        offset = 0
        for raw_key, raw_value in sorted(request.headers.raw, key=lambda pair: pair[0].lower() != b"host"):
            key = raw_key.decode("ascii")
            value = raw_value.decode("utf-8", "surrogateescape")
            owner, prefix = (headers or {}).get(key.lower(), (None, ""))
            line = key + ": " + value + "\r\n"
            if value.startswith(prefix):
                start = offset + len(key) + 2 + len(prefix)
                spans.extend(self.credential_span(value[len(prefix):], owner, start))
            lines.append(line)
            offset += len(line)
        self.check_text("".join(lines) + "\r\n", spans)
        self.check_body(request.content.decode("utf-8", "surrogateescape"), fields)

    def check_body(self, body, fields=None):
        """检查请求正文。fields 把顶层字段名映射到凭据位置；豁免区间只绑定该字段且值与凭据相同。"""
        if not fields or not body:
            self.check_text(body)
            return
        # HTTPX 的 JSON 编码是紧凑的顶层对象。按成员边界定位，重复字段不予豁免。
        parsed = decode(body)
        cursor = 1
        spans = []
        for key, item in parsed.items():
            key_wire = compact(key) + ":"
            require(body.startswith(key_wire, cursor), "请求字段边界未确认")
            cursor += len(key_wire)
            wire, end = json.JSONDecoder().raw_decode(body, cursor)
            self.check(key)
            self.check(wire, fields.get(key))
            if isinstance(item, str) and body[cursor:end] == '"' + item + '"':
                spans.extend(self.credential_span(item, fields.get(key), cursor + 1))
            cursor = end + 1
        self.check_text(body, spans)

    def sdk(self, outlet, value):
        self.require_clear()
        self.check_sdk_fields(outlet, value)

    def check_sdk_fields(self, outlet, value):
        if outlet == "tenant_credential":
            # 令牌换代（G581/G582）：飞书新旧令牌共用固定前缀，旧令牌对共有片段的登记改归新令牌，
            # 否则换令牌后取令牌即冲突、此后全部外发被拦。旧令牌整值与其余片段照旧登记、照旧拦截。
            for fragment in credential_fragments((value, value.strip()), 8):
                owners = self.fragments.get(fragment)
                if owners:
                    owners.difference_update([owner for owner in owners
                                              if isinstance(owner, tuple) and owner[0] == "tenant" and owner[1] != value])
            self.configure({("tenant", value): value})
            self.check(value, ("tenant", value))
            return
        if outlet == "http":
            request, purpose, token = value
            fields = {"message": {"receive_id": "FEISHU_CHAT_ID"},
                      "token": {"app_id": "FEISHU_APP_ID", "app_secret": "FEISHU_APP_SECRET"},
                      "endpoint": {"AppID": "FEISHU_APP_ID", "AppSecret": "FEISHU_APP_SECRET"}}
            self.check_http(request, headers={"authorization": (("tenant", token), "Bearer ")},
                            fields=fields.get(purpose), chat_path=purpose == "members")
            return
        if outlet == "approval_scope":
            self.check(digest("\0".join(value).encode()))
            return
        positions = {
            "message": {"receive_id": "FEISHU_CHAT_ID"},
            "members": {"chat_id": "FEISHU_CHAT_ID"},
            "endpoint": {"AppID": "FEISHU_APP_ID", "AppSecret": "FEISHU_APP_SECRET"},
            "token": {"app_id": "FEISHU_APP_ID", "app_secret": "FEISHU_APP_SECRET"},
        }
        if outlet in positions:
            if outlet == "message":
                self.check(decode(value["content"]))
            for key, item in value.items():
                self.check(key)
                self.check(item, positions[outlet].get(key))
        else:
            self.check(value)


def check_outlet(value):
    guard = _outlet.get()
    if guard is not None:
        guard.check(value)


def require(condition, reason, error_type=Stop):
    if not condition:
        raise error_type(reason)


def utc(value, *, platform=False):
    require(isinstance(value, str) and len(value) > 10 and value[10] in ("T", " "),
            "时刻格式无效")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None and platform:
        parsed = parsed.replace(tzinfo=_PLATFORM_TZ)
    require(parsed.tzinfo is not None, "登记时刻缺少时区")
    return parsed.astimezone(UTC)


def uuid_record(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value.lower()
    except ValueError:
        return False


def at(value, keys):
    require(isinstance(keys, list), "响应取值路径无效")
    for key in keys:
        value = value[key]
    return value


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, "JSON 包含重复字段")
        result[name] = value
    return result


def bad_constant(_):
    raise Stop("JSON 含无效数值")


def decode(value):
    return json.loads(value, object_pairs_hook=unique_object, parse_constant=bad_constant)


def compact(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require_private_directory(path, reason):
    try:
        mode = path.lstat().st_mode
    except OSError:
        raise Stop(reason) from None
    require(S_ISDIR(mode) and mode & 0o777 == 0o700, reason)


def private_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        mode = os.fstat(fd).st_mode
        require(S_ISREG(mode) and mode & 0o777 == 0o600, "私有文件须为 0600")
        data = stream.read(_LIMIT + 1)
        require(len(data) <= _LIMIT, "私有文件超出限制")
        return data


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def exclusive(path, value):
    check_outlet((path.name, value, compact(value) + "\n"))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(compact(value) + "\n")
        stream.flush()
        os.fsync(fd)
    sync_directory(path.parent)


_RECONCILED = {"create_reconciled_read", "create_reconciled_read_unconfirmed",
               "readback_unconfirmed", "create_reconciled_candidate"}


def valid_policy_name(name):
    return receipt(name) and len(name) > len(_PREFIX) and not any(c in name for c in "\r\n<>")


def creation_state(rows):
    """在台账锁内按同号事件顺序判断。无法解释的组合一律冻结。"""
    name = rows[0].get("name")
    if not valid_policy_name(name) or not name.startswith(_PREFIX) or any(
        row.get("name") != name or row.get("is_test") is not True for row in rows
    ):
        return "conflict"
    before_write = {"create_reserved", "card_published", "create_attempt", "aborted_before_write", "approval_closed"}
    if any(row.get("event") in before_write and row.get("record_id") is not None for row in rows):
        return "conflict"
    events = [row.get("event") for row in rows]
    reserved = events[:1] == ["create_reserved"]
    start = int(reserved)
    if events[start:start + 1] == ["card_published"]:
        start += 1
    pending = events[start:]
    if not pending:
        return "reserved"
    attempted = pending[:1] == ["create_attempt"]
    if attempted:
        pending = pending[1:]
    if not pending:
        return "attempt"
    if reserved and pending in (["aborted_before_write"], ["aborted_before_write", "approval_closed"]):
        writes = rows[start + int(attempted)].get("allowed_writes")
        if type(writes) is int and writes == 0:
            return "aborted"
    if pending == ["create_unknown"]:
        return "unknown"
    if pending[:1] == ["create_unknown"] and len(pending) == 2 and pending[1] in _RECONCILED:
        return "reconciled"
    if attempted and pending[:1] == ["created"]:
        if pending == ["created", "readback_compared"]:
            return "compared"
        if pending in (["created"], ["created", "readback_unconfirmed"]):
            return "used"
        if pending[:2] == ["created", "readback_compared"] and pending[2:] in (
            ["delete_attempt"], ["delete_unconfirmed"], ["delete_attempt", "delete_unconfirmed"],
            ["delete_attempt", "delete_verified"],
        ):
            return "used"
    return "conflict"


class Ledger:
    def __init__(self, stream, directory, registration, name):
        self.stream = stream
        self.directory = directory
        self.registration = registration
        self.name = name

    def append(self, event, record_id=None, **results):
        row = dict(registration=self.registration, event=event, name=self.name,
                   record_id=record_id, is_test=True, utc=datetime.now(UTC).isoformat(), **results)
        check_outlet((row, compact(row) + "\n"))
        self.stream.write(compact(row) + "\n")
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def records(self):
        self.stream.seek(0)
        return [decode(line) for line in self.stream]

    def check_available(self):
        rows = self.records()
        require(not any(row["registration"] == self.registration for row in rows), "登记编号已使用")
        histories = defaultdict(list)
        for row in rows:
            histories[row["registration"]].append(row)
        for history in histories.values():
            state = creation_state(history)
            require(state != "reserved", "本 Trace 可能存在未清理单据，须对账")
            require(state == "aborted", "本 Trace 建单资格已占用，须对账")
        reserved = [row["registration"] for row in rows if row["event"] == "create_reserved"]
        anchor = self.directory / "trace-12-create.lock"
        if reserved:
            require(decode(private_bytes(anchor)) == {"registration": reserved[0]}, "资格锁与台账不符")
        else:
            require(not path_present(anchor, "本 Trace 建单资格已占用，须对账"), "本 Trace 建单资格已占用，须对账")
        return anchor, not reserved

    def reserve(self):
        anchor, first = self.check_available()
        if first:
            exclusive(anchor, {"registration": self.registration})
        self.append("create_reserved")

    def registered(self, record_id):
        rows = [row for row in self.records() if row["registration"] == self.registration]
        created = [row for row in rows if row["event"] == "created"]
        compared = [row for row in rows if row["event"] == "readback_compared" and row["record_id"] == record_id]
        require(len(compared) == 1 and type(compared[0].get("total")) is int and compared[0]["total"] > 0
                and compared[0].get("counts") == {"一致": compared[0]["total"]}
                and not any(row["event"] == "readback_unconfirmed" for row in rows), "全项回读尚未确认")
        require(creation_state(rows) == "compared"
                and uuid_record(record_id) and self.name.startswith(_PREFIX) and len(created) == 1
                and created[0]["is_test"] is True and created[0]["name"] == self.name
                and uuid_record(created[0]["record_id"])
                and created[0]["record_id"].lower() == record_id.lower(), "建单台账不符或已尝试清理")


@contextmanager
def ledger_open(directory, registration, name):
    fd = os.open(directory / "trial-orders.jsonl",
                 os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as stream:
        mode = os.fstat(fd).st_mode
        require(S_ISREG(mode) and mode & 0o777 == 0o600, "建单台账权限不符")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sync_directory(directory)
        yield Ledger(stream, directory, registration, name)


def receipt(value):
    return isinstance(value, str) and bool(value.strip())


def single_option(items, error):
    require(len(items) == 1 and isinstance(option := items[0], dict)
            and receipt(option.get("key")) and receipt(option.get("value")), error)
    return option["key"], option["value"]


def notice_recipients(config):
    rows = config.get("notice_recipients") if isinstance(config, dict) else None
    require(isinstance(rows, list) and bool(rows) and all(
        isinstance(row, dict) and row.keys() == {"key", "label", "role"}
        and receipt(row["key"]) and receipt(row["label"])
        and row["role"] in ("approver", "configurator", "owner") for row in rows
    ), "通知名单配置无效")
    recipients = {row["key"]: row for row in rows}
    require(len(recipients) == len(rows), "通知名单配置无效")
    return recipients


def notice_summary(recipients, notices):
    return [{"通知对象": row["label"], "已回执": isinstance(notices, dict) and receipt(notices.get(key))}
            for key, row in recipients.items()]


def require_notices(recipients, evidence):
    roles = {row["role"] for row in recipients.values()}
    if "notice_waiver" in evidence:
        require(receipt(evidence["notice_waiver"]), "免通知登记无效")
        require(len(recipients) == 1 and roles == {"owner"}, "免通知名单须仅含产品负责人")
    else:
        require({"approver", "configurator"} <= roles, "通知名单须覆盖审批人与配置人")
    notices = evidence.get("notices", {})
    require(isinstance(notices, dict), "通知回执登记无效")
    missing = [key for key in recipients if not receipt(notices.get(key))]
    require(not missing, "通知回执缺失：" + compact(missing))
    require(not (notices.keys() - recipients.keys()), "通知回执含未登记对象")
    require(len({value.strip() for value in notices.values()}) == len(recipients), "通知回执重复")


def no_log_continuation(result):
    return result.get("flag", False) is False and result.get("lastMark") in (None, "")


def preflight(evidence, recipients, config_data, draft_data, login_data, clock):
    require(evidence.get("is_test") is True, "登记须明确授权测试单")
    require(all(receipt(evidence.get(key)) for key in _EVIDENCE), "当次前置留痕不完整")
    require_notices(recipients, evidence)
    reviews = evidence.get("two_reviews")
    require(isinstance(reviews, dict)
            and all(receipt(reviews.get(key)) for key in ("internal", "external"))
            and reviews["internal"] != reviews["external"], "缺少两层审核的独立回执")
    for key, data in (("config", config_data), ("draft", draft_data), ("login", login_data)):
        require(digest(data) == evidence[key + "_sha256"], "私有文件摘要与登记不符")
    window = Window(utc(evidence["window"]["start"]), utc(evidence["window"]["end"]))
    require(window.contains(clock()), "验收窗口未开启")
    return window


def https_origin(origin):
    parts = urlsplit(origin)
    require(parts.scheme == "https" and parts.hostname is not None
            and re.fullmatch(r"[a-z0-9.-]+", parts.hostname) is not None
            and not (parts.username or parts.password or parts.path or parts.query or parts.fragment),
            "官方接口须为规范 HTTPS 源")
    canonical = "https://" + parts.hostname + (f":{parts.port}" if parts.port else "")
    require(origin == canonical, "官方接口须为规范 HTTPS 源")
    return canonical


def valid_path(path):
    return (isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", path) is not None
            and all(segment not in ("", ".", "..") for segment in path[1:].split("/")))


def secret_safe(value):
    return isinstance(value, str) and re.fullmatch(r"[!-~]+", value) is not None


def extract_token(logged, name):
    require(receipt(name), "会话 cookie 名称未登记")
    matches = [cookie for cookie in logged["cookies"] if cookie["name"] == name]
    require(len(matches) == 1, "登录会话无法核实")
    cookie = matches[0]
    require(cookie["domain"] in (_CREATE_HOST, ".mingdao.com", "mingdao.com")
            and isinstance(cookie.get("path"), str)
            and (_CREATE_PATH == cookie["path"] or _CREATE_PATH.startswith(cookie["path"].rstrip("/") + "/"))
            and type(cookie.get("expires")) in (int, float)
            and (cookie["expires"] == -1 or cookie["expires"] > time.time())
            and secret_safe(cookie["value"]), "登录会话无法核实")
    return cookie["value"]


@dataclass(frozen=True, repr=False)
class Record:
    record_id: str
    name: str
    status: str
    updated_at: datetime
    platform_status: str | int


_MISSING = object()
_NO_CELL = object()


class Official:
    """明道云 v3 官方接口。读取、日志和删除绑定到建单目标表。"""

    def __init__(self, config, token, app_id, client):
        require(secret_safe(token) and secret_safe(app_id), "官方接口鉴权配置无效")
        self.config, self.client = config, client
        self.reconciling = False
        self._headers = {"Authorization": "Bearer " + token, "HAP-Appid": app_id}
        self.origin = https_origin(config["origin"])
        for action in ("read", "search", "logs", "delete"):
            path = config[action]["path"]
            bound = action in ("read", "logs", "delete")
            require(path.count("{record_id}") == int(bound)
                    and valid_path(path.replace("{record_id}", "placeholder")), "官方接口路径无效")
        list_path = r"/v3/app/worksheets/[A-Za-z0-9_-]+/rows/list"
        search = config["search"]
        views = search["view_ids"]
        require(re.fullmatch(list_path, search["path"]) is not None
                and receipt(search["name_control"])
                and isinstance(views, list) and bool(views)
                and all(receipt(view) for view in views) and len(set(views)) == len(views),
                "官方查询配置无效")
        tag_relation = config.get("tag_relation")
        require(isinstance(tag_relation, dict) and isinstance(keys := tag_relation.get("name_keys"), list)
                and 1 <= len(keys) <= 2 and all(receipt(key) for key in keys)
                and len(set(keys)) == len(keys), "用户标签名称键配置无效")
        read_path = config["search"]["path"].removesuffix("/list") + "/{record_id}"
        require(config["read"]["path"] == read_path
                and config["logs"]["path"] == read_path + "/logs"
                and config["delete"]["path"] == read_path
                and config["delete"]["method"] == "DELETE", "官方记录、日志或删除入口未绑定同一张表")
        self.page_size = config.get("page_size", 50)
        self.page_limit = config.get("page_limit", 20)
        self.log_page_limit = config["logs"].get("page_limit", _LOG_PAGE_SIZE)
        require(all(type(limit) is int and limit > 0
                    for limit in (self.page_size, self.page_limit, self.log_page_limit))
                and self.log_page_limit <= _LOG_PAGE_SIZE,
                "官方分页上限配置无效")
        require(receipt(config["status_control"])
                and config["status_control"] not in _OFFICIAL_METADATA
                and config["search"]["name_control"] not in _OFFICIAL_METADATA
                and config["status_control"] != config["search"]["name_control"], "官方记录字段配置无效")
        deletion = config["delete"]
        condition = deletion["condition"]
        require((condition is None or (receipt(condition) and condition not in ("permanent", "triggerWorkflow")))
                and deletion.get("condition_value", "status") == "status", "官方删除条件配置无效")
        read = config["read"]
        miss_status = read["missing_status"]
        require(type(miss_status) is int and (200 <= miss_status < 300 or miss_status in (404, 410))
                and isinstance(read["missing_key"], list) and bool(read["missing_key"])
                and read["missing_key"] != ["success"] and read["missing_value"] is not None,
                "记录不存在信号配置无效")

    def check_wire_request(self, request):
        guard = _outlet.get()
        if guard:
            if not self.reconciling:
                guard.require_clear()
            guard.check_http(request, headers={
                "authorization": (self.config["token_key"], "Bearer "),
                "hap-appid": (self.config["app_id_key"], ""),
            })

    def _request(self, action, record_id="", *, body=None, params=None, timeout=None, relation_control=None, row_path=None):
        if row_path or action in ("read", "logs", "delete", "relations", "tasks"):
            require(uuid_record(record_id), "记录编号格式无效")
        spec = self.config["read" if action == "relations" else action]
        url = self.origin + (row_path or spec["path"]).replace("{record_id}", record_id)
        if action == "relations":
            require(receipt(relation_control) and re.fullmatch(r"[A-Za-z0-9_-]+", relation_control),
                    "官方关联字段配置无效")
            url += "/relations/" + relation_control
        method = {"delete": "DELETE", "search": "POST", "tariffs": "POST", "tag_search": "POST"}.get(action, "GET")
        if row_path:
            method = "GET"
        options = {} if timeout is None else {"timeout": timeout}
        check_outlet((method, url, body, params))
        guard = _outlet.get()
        if guard and not (action == "search" and self.reconciling):
            guard.require_clear()
        failed = False
        try:
            with self.client.stream(method, url, json=body, params=params, follow_redirects=False,
                                    headers=self._headers, **options) as response:
                buffer = bytearray()
                for chunk in response.iter_bytes():
                    buffer.extend(chunk)
                    require(len(buffer) <= _LIMIT, "官方接口响应超出限制")
                status = response.status_code
            payload = decode(buffer)
        except OutletConflict:
            raise
        except Exception:
            failed = True
        if failed:
            raise Stop("官方接口请求或响应未确认")
        if guard and (guard.started or (action == "search" and self.reconciling)):
            guard.check(payload)
        if action == "read" and status == spec["missing_status"]:
            try:
                marker = at(payload, spec["missing_key"])
            except (KeyError, TypeError, IndexError):
                marker = None
            if (isinstance(payload, dict) and payload.get("success") is False
                    and type(marker) is type(spec["missing_value"]) and marker == spec["missing_value"]):
                return _MISSING
        require(200 <= status < 300 and isinstance(payload, dict) and payload.get("success") is True,
                "官方接口结果未确认")
        if action == "logs":
            require(no_log_continuation(payload), "状态历史不能证明完整")
        error_code = payload.get("error_code", 1)
        require(type(error_code) is int and error_code == 1, "官方接口结果未确认")
        data = payload.get("data")
        if action in ("search", "relations", "tariffs", "tag_search") and not row_path:
            require(isinstance(data, dict), "官方分页结果未确认")
            require(not (payload.keys() - {"success", "data", "error_code", "error_msg", "total", "pageIndex",
                                           "pageSize", "hasMore", "snapshotVersion", "uniqueConstraint"}), "官方分页外层信号未确认")
            data = data.copy()
            for key in ("total", "pageIndex", "pageSize", "hasMore", "snapshotVersion", "uniqueConstraint"):
                if key in payload:
                    require(key not in data or compact(data[key]) == compact(payload[key]), "官方分页信号冲突")
                    data[key] = payload[key]
        return data

    def read(self, record_id, *, budget=None):
        timeout = None if budget is None else httpx.Timeout(
            min(_READ_TIMEOUT, budget), connect=min(_CONNECT_TIMEOUT, budget),
        )
        return self._request("read", record_id, timeout=timeout)

    def relations(self, record_id, control):
        def fetch(page):
            return self._request("relations", record_id, relation_control=control,
                                 params={"pageIndex": page, "pageSize": _RELATION_PAGE_SIZE})
        return list(self.page_rows(fetch, _RELATION_PAGE_SIZE, relation=True))

    def page_rows(self, fetch, requested, *, relation=False, snapshot=None, require_page_signal=False):
        reason = "官方关联行结果不完整，需人工" if relation else "官方查询结果不完整"
        total = capacity = None
        count = 0
        seen = set()
        for page in range(1, self.page_limit + 1):
            result = fetch(page)
            require(isinstance(result, dict) and result.keys() <= {"rows", "total", "pageIndex", "pageSize",
                                                                    "hasMore", "snapshotVersion", "uniqueConstraint"}, reason)
            rows = result.get("rows")
            size = result.get("pageSize", requested)
            index = result.get("pageIndex", page)
            require(type(index) is int and index == page and type(size) is int and 0 < size <= requested
                    and capacity in (None, size) and isinstance(rows, list) and len(rows) <= size, reason)
            capacity = size
            count += len(rows)
            reported = result.get("total")
            if relation or "total" in result or total is not None:
                require(type(reported) is int and reported >= count and total in (None, reported), reason)
                total = reported
            if snapshot is not None:
                require(result.get("snapshotVersion") == snapshot and total is not None, reason)
            if require_page_signal or ("tag_search" in self.config and not relation):
                require(total is not None or type(result.get("hasMore")) is bool, reason)
            for row in rows:
                require(isinstance(row, dict) and uuid_record(row.get("rowId")),
                        "官方关联行记录编号未确认" if relation else "官方查询记录编号未确认")
                identity = row["rowId"].lower()
                if relation or "tag_search" in self.config or total is not None or "hasMore" in result or "pageIndex" in result:
                    require(identity not in seen, reason)
                seen.add(identity)
                yield row
            more = result.get("hasMore", count < total if total is not None else len(rows) == size)
            require(type(more) is bool and (total is None or more == (count < total))
                    and (not more or rows), reason)
            if relation and "pageIndex" not in result and "hasMore" not in result:
                require(not more and len(rows) < size, reason)
            if not more:
                return
        raise Stop("官方查询超过分页上限，需人工")

    def detail(self, raw, record_id):
        require(uuid_record(record_id) and isinstance(raw, dict) and uuid_record(raw.get("rowId"))
                and raw["rowId"].lower() == record_id.lower(),
                "官方详情记录编号未确认")
        return raw

    def record(self, raw):
        error = "官方记录标识或状态未确认"
        record_id = raw.get("rowId")
        name = raw.get(self.config["search"]["name_control"])
        state = raw.get(self.config["status_control"])
        require(uuid_record(record_id) and receipt(name), error)
        status_map = self.config["status_map"]
        if isinstance(state, list):
            state, label = single_option(state, error)
            by_key, by_label = status_map.get(state), status_map.get(label)
            require(by_key is None or by_label is None or by_key == by_label, error)
            status = by_key if by_key is not None else by_label
        else:
            require(type(state) in (int, str), error)
            status = status_map.get(str(state))
        require(status is not None, error)
        return Record(record_id, name, status, utc(raw["_updatedAt"], platform=True), state)

    def find(self, name, fold=None, *, require_page_signal=False):
        """官方同名查询：明道云端按原串精确查询。fold 为归一函数时（#154 正式单传入 `name_key`），查询前按它算出
        本条的归一名，返回后候选行名称按同一函数归一、与本条相同即算同名命中；未传时按原串逐字相等（X5 不变）。"""
        same = fold or (lambda value: value)
        wanted = same(name)
        spec = self.config["search"]
        control = spec["name_control"]
        condition = {"type": "condition", "field": control, "operator": "eq", "value": name}
        records = {}
        for view in spec["view_ids"]:
            def fetch(page):
                return self._request("search", body={
                    "viewId": view, "pageSize": self.page_size, "pageIndex": page,
                    "filter": {"type": "group", "logic": "AND", "children": [condition]},
                })
            for row in self.page_rows(fetch, self.page_size, require_page_signal=require_page_signal):
                require(receipt(row.get(control)), "官方查询返回无效名称")
                key = row["rowId"].lower()
                previous = records.setdefault(key, (row["rowId"], row[control]))
                require(previous[1] == row[control], "官方查询同一记录名称冲突")
        return [record for record, value in records.values() if same(value) == wanted]

    def tag_index(self, scope, *, approval_clock=None):
        """独立授权指定全表视图及写入窗口内的唯一性证明。任何未知均先于查询停止。"""
        spec = self.config.get("tag_search")
        error = "标签表范围或全名唯一性证明未确认"
        require(isinstance(scope, dict) and isinstance(spec, dict)
                and spec.keys() == {"path", "view", "name_control"}
                and all(scope.get(k) == v for k, v in spec.items())
                and re.fullmatch(r"/v3/app/worksheets/[A-Za-z0-9_-]+/rows/list", spec["path"])
                and all(receipt(spec[k]) for k in ("view", "name_control"))
                and scope.get("origin") == self.origin and scope.get("coverage") == "full_table"
                and scope.get("app_sha256") == digest(self._headers["HAP-Appid"].encode())
                and receipt(scope.get("snapshot")), error)
        if approval_clock is not None:
            require(utc(scope["unique_until"]).timestamp() > approval_clock(), error)

        def fetch(page):
            result = self._request("tag_search", body={"viewId": spec["view"], "pageIndex": page,
                                                        "pageSize": self.page_size})
            if approval_clock is not None:
                constraint = {"field": spec["name_control"], "coverage": "full_table", "enforced": True,
                              "version": scope["snapshot"], "validUntil": scope["unique_until"]}
                require(compact(result.get("uniqueConstraint")) == compact(constraint), error)
            return result
        first = fetch(1)
        snapshot = first.get("snapshotVersion")
        require(receipt(snapshot) and (approval_clock is None or snapshot == scope["snapshot"]), error)
        by_name = {}
        for row in self.page_rows(lambda page: first if page == 1 else fetch(page), self.page_size, snapshot=snapshot):
            name = row.get(spec["name_control"])
            require(receipt(name), error)
            by_name.setdefault(name, []).append(row["rowId"].lower())
        return by_name

    def verified_tag_version(self, scope, tags, selected, clock):
        error = "标签表范围或全名唯一性证明未确认"
        by_name = self.tag_index(scope, approval_clock=clock)
        require(len(tags) == len(selected) and all(by_name.get(tag) == [item["sid"].lower()]
                for tag, item in zip(tags, selected)) and utc(scope["unique_until"]).timestamp() > clock(), error)
        return digest(compact([scope, by_name]).encode())

    def tag_facts(self, scope, row_id):
        columns = scope["columns"]
        require(columns.keys() == {"name", "end", "shadow", "complete"}
                and columns["name"] == scope["name_control"] and len(set(columns.values())) == len(columns)
                and all(receipt(col) and col not in _OFFICIAL_METADATA for col in columns.values()), "标签列未确认")
        path = scope["path"].removesuffix("/list") + "/{record_id}"
        row = self.detail(self._request("tag_search", row_id, row_path=path), row_id)
        return {"id": row["rowId"], **{k: row[col] for k, col in columns.items()}}

    def selected_tag_names(self, scope, selected):
        # 表地址和全名列已经由全表唯一性查询核实，详情只读相同表的已选行。
        path = scope["path"].removesuffix("/list") + "/{record_id}"
        names = []
        for item in selected:
            row_id = item["sid"]
            row = self.detail(self._request("tag_search", row_id, row_path=path), row_id)
            name = row.get(scope["name_control"])
            require(receipt(name), "所选标签全名未确认")
            names.append(name)
        return names

    def source_columns(self, action, scope, keys, suffix):
        reason = "平台来源读取范围未确认"
        spec = self.config.get(action)
        require(isinstance(scope, dict) and isinstance(spec, dict)
                and scope.get("origin") == self.origin and scope.get("path") == spec.get("path")
                and scope.get("app_sha256") == digest(self._headers["HAP-Appid"].encode())
                and re.fullmatch(r"/v3/app/worksheets/[A-Za-z0-9_-]+/rows/" + re.escape(suffix), spec["path"]), reason)
        columns = scope.get("columns")
        require(isinstance(columns, dict) and columns.keys() == keys
                and all(receipt(key) and key not in _OFFICIAL_METADATA for key in columns.values())
                and len(set(columns.values())) == len(columns), reason)
        return columns

    def scoped_row(self, action, scope, keys, row_id, *, listed=False):
        columns = self.source_columns(action, scope, keys, "list" if listed else "{record_id}")
        path = scope["path"].removesuffix("/list") + "/{record_id}" if listed else scope["path"]
        raw = self.detail(self._request(action, row_id, row_path=path), row_id)
        return {"id": raw["rowId"], **{key: raw[column] for key, column in columns.items()}}

    def current_tariffs(self, scope):
        keys = {"package", "price_plan", "price_plan_id", "unit", "start", "end", "amount", "version", "cycle"}
        columns = self.source_columns("tariffs", scope, keys, "list")
        require(scope.get("coverage") == "full_table" and receipt(scope.get("view"))
                and receipt(scope.get("snapshot")), "当前资费表范围未确认")

        def fetch(page):
            return self._request("tariffs", body={"viewId": scope["view"], "pageIndex": page, "pageSize": self.page_size})

        return sorted(({"id": row["rowId"], **{key: row[column] for key, column in columns.items()}}
                       for row in self.page_rows(fetch, self.page_size, snapshot=scope["snapshot"])), key=compact)

    def current_task(self, scope, row_id, column):
        columns = self.source_columns("tasks", scope, {"company", "package", "status"}, "{record_id}")
        require(uuid_record(row_id) and scope.get("record_id") == row_id and columns["status"] == column,
                "关联任务登记未确认")
        row = self.detail(self._request("tasks", row_id), row_id)
        return {"id": row["rowId"], **{key: row[col] for key, col in columns.items()}}

    def concurrent_rows(self, scope):
        reason = "同期政策完整来源未确认"
        require(isinstance(scope, dict) and scope.get("path") == self.config["search"]["path"]
                and scope.get("origin") == self.origin and scope.get("coverage") == "full_table"
                and scope.get("app_sha256") == digest(self._headers["HAP-Appid"].encode())
                and receipt(scope.get("view")) and receipt(scope.get("snapshot")), reason)
        columns = scope.get("columns")
        require(isinstance(columns, dict) and columns.keys() == {"name", "company", "end", "created_at"}
                and all(receipt(key) for key in columns.values()) and len(set(columns.values())) == len(columns)
                and all(key not in _OFFICIAL_METADATA or (name == "created_at" and key == "_createdAt")
                        for name, key in columns.items()), reason)

        def fetch(page):
            return self._request("search", body={"viewId": scope["view"], "pageIndex": page, "pageSize": self.page_size})

        rows = [{"id": row["rowId"], **{name: row[key] for name, key in columns.items()}}
                for row in self.page_rows(fetch, self.page_size, snapshot=scope["snapshot"])]
        return sorted(rows, key=lambda row: row["id"])

    def history(self, current):
        result = self._request("logs", current.record_id, params={"pageIndex": 1, "pageSize": _LOG_PAGE_SIZE})
        require(isinstance(result, dict) and result.keys() <= {"logs", "flag", "lastMark"}
                and no_log_continuation(result) and isinstance(rows := result.get("logs"), list)
                and 0 < len(rows) < self.log_page_limit, "状态历史不能证明完整")
        status_map = self.config["status_map"]
        allowed = (_NEW, _PENDING)
        invalid_status = "状态历史包含待配置、后续状态或未确认的状态"
        for row in rows:
            require(isinstance(row, dict) and isinstance(row.get("operator"), dict)
                    and isinstance(content := row.get("content"), dict), "状态历史日志结构无效")
            kind = content.get("type")
            changes = content.get("logData")
            require(type(kind) is int
                    and isinstance(changes, list), "状态历史日志结构无效")
            utc(content.get("_createdAt"), platform=True)
            for change in changes:
                require(isinstance(change, dict) and receipt(change.get("id"))
                        and isinstance(change.get("name"), str)
                        and all(key in change and (change[key] is None or isinstance(change[key], str))
                                for key in ("oldValue", "oldText", "newValue", "newText"))
                        and all(type(change.get(key)) is int for key in ("type", "editType"))
                        and type(change.get("isDeleted")) is bool, "状态历史字段改动结构无效")
                if change["id"] == self.config["status_control"]:
                    require(not change["isDeleted"] and (change["newValue"] or change["newText"]),
                            invalid_status)
                    for value, label in ((change["oldValue"], change["oldText"]),
                                         (change["newValue"], change["newText"])):
                        if value:
                            mapped = status_map.get(value)
                            require(mapped in allowed and (not label or mapped == label), invalid_status)
                        elif label:
                            require(label in allowed, invalid_status)
        return rows

    def delete(self, current):
        condition = self.config["delete"]["condition"]
        body = {"triggerWorkflow": False, "permanent": False}
        if condition is not None:
            body[condition] = current.platform_status
        self._request("delete", current.record_id, body=body)


def calendar_date(value, reason):
    try:
        parsed = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise Stop(reason) from None
    require(parsed.isoformat() == value, reason)
    return parsed


def order_material(export, target):
    reason = "建单草稿缺少整批来源证据"
    require(isinstance(export, dict) and isinstance(export.get("sources"), list)
            and export["sources"] and isinstance(export.get("drafts"), list), reason)
    require(export.get("requires_full_review") is False and export.get("structure_issues") == [],
            "整批结构尚待核对")
    try:
        blocks = [SourceBlock(**block) for block in export["sources"]]
        require(all(receipt(block.id) and receipt(block.source_id) and isinstance(block.text, str)
                    and type(block.start) is int for block in blocks), reason)
        sources = Sources(blocks)
        scopes = {}
        mains = []
        owners = []
        for draft in export["drafts"]:
            scope = draft["scope"]
            policy = draft["policy_id"]
            require(receipt(policy) and scope["id"] == policy and policy not in scopes, "政策标识无效或重复")
            scopes[policy] = draft
            for index, item in enumerate([scope["main"], *scope["continuations"]]):
                span = Span.model_validate(item)
                located = sources.locate(span)
                require(located is not None and (span.text is None or
                        sources.blocks[span.source_id].text[span.start:span.end] == span.text), "政策锚点无效")
                if index == 0:
                    require(not any(intersect(located, other) for other in mains), "政策主段相交")
                    mains.append(located)
            for item in scope.get("exclusive_spans", []):
                located = sources.locate(Span.model_validate(item))
                require(located is not None, "归属声明坐标无效")
                owners.append((policy, located))
        require(target in scopes, "登记目标政策缺失")
        return scopes[target], sources, owners
    except (KeyError, AttributeError, TypeError, ValueError):
        raise Stop(reason) from None


MODEL_FILLED = "模型补全"   # 0.6.4：草稿字段来源「模型补全」（approval/fill.py）

_DEFAULTS = {
    "maintain_mutual_exclusion_group": ("是", "互斥组按默认填是"),
    "effective_multiplier": (1, "生效倍数按默认填 1"),
    "trigger_once": ("否", "是否只触发一次按默认填否"),
    "repeat_bonus": ("是", "多买多送按默认填是"),
    "approval_attachments": ([], "审批件按默认留空"),
    "after_offer": ("恢复原包", "优惠后按默认恢复原包"),
    "forbid_package_change": ("是", "获得优惠后不允许换包按默认填是"),
    "cancel_on_downgrade": ("是", "降包用户取消优惠按默认填是"),
}


def complete_number_in_source(value, quote, sources):
    span = sources.locate(Span.model_validate(quote["span"]))
    blocks = [block for block in sources.blocks.values() if block.source_id == span.source_id]

    def character(offset):
        for block in blocks:
            index = offset - block.start
            if 0 <= index < len(block.text):
                return block.text[index]
        return None

    # 中文整数同样按完整记号核对，保留“三十天”等原文证据。
    digits = "零一二三四五六七八九"
    chinese = digits + "十百千万亿〇两"
    pattern = rf"[+＋−－-]?(?:\d+(?:[,，٬]\d{{3}})*(?:[.．٫]\d+)?|[.．٫]\d+|[{chinese}]+)"
    for match in re.finditer(pattern, quote["text"]):
        left = span.start + match.start()
        right = span.start + match.end()
        # 按原文码点核对，数字两端各四个字符，含记号本身。
        window = (character(offset) for offset in range(left - 4, right + 4))
        if any(char and (unicodedata.category(char) == "Pd" or char == "负" or "HYPHEN" in unicodedata.name(char, "")
                         or unicodedata.category(char) == "Sm" and "MINUS" in unicodedata.name(char, ""))
               for char in window):
            return False
        before, after = character(left - 1), character(right)
        if (before is None and left != 0) or (after is None and any(b.start > right for b in blocks)):
            continue
        if before and (before.isdecimal() or before in ".．٫−+＋－-负点" + chinese
                       or before in ",，٬" and (character(left - 2) or "").isdecimal()):
            continue
        if after and (after.isdecimal() or after in ".．٫点" + chinese or
                      after in ",，٬" and (character(right + 1) or "").isdecimal()):
            continue
        token = match.group().translate(str.maketrans("＋－−．٫〇两", "+--..零二", ",，٬"))
        if token[-1] in chinese:
            sign = -1 if token.startswith("-") else 1
            token = token.lstrip("+-")
            if all(char in digits for char in token):
                number = int("".join(str(digits.index(char)) for char in token))
            else:
                # 核对标准位值拼写，避免把不完整的单位串解释成数值。
                integer = Decimal(str(value)) * sign
                if integer != integer.to_integral_value() or not 0 < integer < 10000:
                    continue
                number = int(integer)
                spelling = ""
                for power, digit in zip(("千", "百", "十", ""), f"{number:04d}", strict=True):
                    if digit != "0":
                        spelling += digits[int(digit)] + power
                    elif spelling and not spelling.endswith("零"):
                        spelling += "零"
                spelling = spelling.rstrip("零")
                if token != spelling and not (spelling.startswith("一十") and token == spelling[1:]):
                    continue
            observed = sign * number
        else:
            observed = Decimal(token)
        if observed == Decimal(str(value)):
            return True
    return False


def check_derivation(name, value, result, draft, declared, reason, catalog=None):
    dependencies = {
        "policy_type": ["user_tags"], "policy_name": ["user_tags"],
        "packages": ["benefit_type", "company", "start_date", "packages"],
        "company": ["country", "company", "company_keyword"],
        "tariff": ["start_date", "tariff"], "after_offer_package": ["after_offer_package"],
        "recharge_amount": ["start_date", "amount_mode", "tariff", "tariff_multiplier"],
    }
    require(result.get("input_fields") == dependencies.get(name) and name in dependencies, reason)
    results = draft["field_results"]
    evidence = list(declared)
    for key in dependencies[name]:
        if key != name:
            evidence.extend(results[key]["evidence"])
    require(all(q in evidence for q in result["evidence"]), reason)
    original = result["statement"]["value"]
    if name == "policy_type":
        require(value == "定向政策" and original in (None, "定向政策"), reason)
    elif name == "policy_name":
        # #221 S-1-6：政策名取唯一标签，或去掉 _image 后的标签；原文「名称」是标题（含中文或空白）时按原文未写处理。
        tags = draft["user_tags"]["value"]
        require(len(tags) == 1, reason)
        allowed = (tags[0], tag_policy_name(tags[0]))
        require(value in allowed and (original is None or original in allowed
                                      or (is_title_like(original) and value == tag_policy_name(tags[0]))), reason)
    elif name == "packages":
        require(isinstance(draft["scope"].get("has_title"), bool) and isinstance(original, list)
                and isinstance(value, list), reason)
        require(derived_packages_match(original, value, draft["benefit_type"]["value"], draft.get("hints") or []),
                reason)
    elif name == "recharge_amount":
        if draft["amount_mode"]["value"] != "节目包资费" or original is not None:
            require(compact(value) == compact(original) and declared, reason)
    elif name == "after_offer_package":
        # #221 S-1-6：到期目标包按受信表归一取名（catalog_package），与解析侧同一套查表。
        catalog = load_benefit_catalog() if catalog is None else catalog
        require(isinstance(original, str) and catalog_package(catalog, original) == value, reason)
    elif name == "company":
        # F7（0.6.4）：公司主体写的是私有对照表登记的别名时（R10.alias），取值是该别名对应公司的显示名。
        require(original is None or original == value or result.get("rule") == "R10.alias", reason)


def _package_name_matches(raw, derived, hints, *, alias):
    """解析侧查表的同一套命名规则重算（parse.packages.resolve_offer）：逐字、归一后完整名、剥一段平台前缀；
    别名只在当前节目包位置，且须有解析侧留下的别名提示。查不实返回 False。"""
    if not (receipt(raw) and receipt(derived)):
        return False
    key = normalize_package_name(raw)
    if key and normalize_package_name(derived) == key:
        return True
    if "_" in derived and normalize_package_name(derived.split("_", 1)[1]) == key:
        return True
    return alias and ALIAS_HINT.format(raw=raw, name=derived) in hints


def _expanded_names(raw):
    """并列平台写法（「XA/XB Gold」）按平台展开为各平台名；不是并列写法返回 [raw]。"""
    match = _PARALLEL.match(raw or "") if isinstance(raw, str) else None
    if match is None:
        return [raw]
    platforms = [token for token in _PLATFORM_SPLIT.split(match.group(1)) if token]
    if len(platforms) < 2 or len({t.casefold() for t in platforms}) != len(platforms):
        return [raw]
    return [f"{token} {match.group(2).strip()}" for token in platforms]


def derived_packages_match(original, value, benefit_type, hints):
    """#221 S-1-6：节目包派生值按解析侧同一套查表规则重算比对，不要求逐字相等。

    申请所列每行按并列平台展开后依次对应派生行（申请行数可少于派生行数）；当前包按 `_package_name_matches`；
    受赠包按归一后的名称比：赠送时长为「当前包_copy」且申请受赠包只能为空、当前包或其 _copy；其余类型为
    「申请受赠包查得的基本包_copy」。派生行全部用完才算一致，任何一处对不上即拦。"""
    if not isinstance(original, list) or not isinstance(value, list) or not original or not value:
        return False
    rows = iter(value)
    for source in original:
        if not (isinstance(source, dict) and set(source) == {"current_package", "gift_package"}):
            return False
        currents = _expanded_names(source["current_package"])
        gifts = _expanded_names(source["gift_package"]) if source["gift_package"] is not None else [None]
        # 与 parse.packages.expanded 同口径：当前包并列时受赠包须为空或同样并列且平台一一对应；当前包不并列时受赠包也不得并列。
        if len(currents) > 1 and gifts == [None]:
            gifts = [None] * len(currents)
        if len(gifts) != len(currents):
            return False
        for raw_current, raw_gift in zip(currents, gifts, strict=True):
            row = next(rows, None)
            if not (isinstance(row, dict) and set(row) == {"current_package", "gift_package"}):
                return False
            current, gift = row["current_package"], row["gift_package"]
            if not (_package_name_matches(raw_current, current, hints, alias=True) and receipt(gift)):
                return False
            gift_key = normalize_package_name(gift)
            if not gift_key.endswith("_copy"):
                return False
            if benefit_type == "赠送时长":
                same = {normalize_package_name(n) for n in (current, raw_current, source["current_package"]) if n}
                same |= {key + "_copy" for key in set(same)}
                if raw_gift is not None and normalize_package_name(raw_gift) not in same:
                    return False
                if gift_key != normalize_package_name(current) + "_copy":
                    return False
            else:
                base = gift[:len(gift) - len("_copy")] if gift.lower().endswith("_copy") else None
                if not (raw_gift is not None and base and _package_name_matches(raw_gift, base, hints, alias=False)):
                    return False
    return next(rows, None) is None


_PARSE_HINT_TEMPLATES = tuple(
    re.compile("^" + re.escape(template).replace(r"\{raw\}", ".+").replace(r"\{name\}", ".+")
               .replace(r"\{names\}", ".+").replace(r"\{count\}", "[0-9]+") + "$")
    for template in (ROWS_HINT, EXPANDED_HINT, ALIAS_HINT, NORMALIZED_HINT, TARGET_NORMALIZED_HINT))


def parse_adjustments(hints):
    """#221 S-1-6：解析侧留下的「自动调整」类提示（固定文案或带包名的模板）。其余提醒不并入。"""
    return [hint for hint in hints or () if isinstance(hint, str)
            and (hint in ADJUSTMENT_HINTS or any(p.fullmatch(hint) for p in _PARSE_HINT_TEMPLATES))]


def verify_company_inputs(draft, sources, owners, snapshot, country):
    result = draft["field_results"]["company"]
    results = draft["field_results"]
    reason = "公司主体查表输入未确认"
    for key in ("country", "company_keyword"):
        operand = results.get(key)
        require(isinstance(operand, dict) and operand.get("program_status") is None, reason)
        statement = operand["statement"]
        require(operand["issues"] == [] and statement.get("candidates") == [], reason)
        if key == "company_keyword" and statement.get("status") == "原文未写":
            require(statement["value"] is None and statement["evidence"] == []
                    and operand["evidence"] == [] and not operand["has_value"], reason)
            continue
        require(statement.get("status") == "确定" and operand.get("needs_confirmation") is False
                and operand["has_value"] is True and operand["evidence"] and statement["evidence"], reason)
        verified = []
        for quote in statement["evidence"]:
            span, _ = sources.locate_quote(Span.model_validate(quote["span"]), quote["text"])
            require(span is not None and receipt(quote["text"]), reason)
            located = sources.locate(span)
            require(not any(policy != draft["policy_id"] and intersect(located, exclusive)
                            for policy, exclusive in owners), reason)
            verified.append({"text": quote["text"], "span": span.model_dump(exclude_none=True)})
        require(verified == operand["evidence"], reason)
    country_input = results["country"]["statement"]["value"]
    aliases = snapshot.get("country_aliases", {})
    require(results["country"]["value"] == country and
            (country_input == country or aliases.get(country_input) == country), reason)
    clues = results["company_keyword"]["statement"]["value"]
    rows = [r for r in snapshot.get("companies", []) if r["country"] == country]
    if clues is None:
        require(result["statement"]["status"] == "原文未写", reason)
        matches = [r for r in rows if not r.get("keyword")]
    else:
        require(isinstance(clues, list) and results["company_keyword"]["value"] == clues, reason)
        matches = [r for r in rows if r.get("keyword") and company_mentioned(r["keyword"], clues)]
    require(len(matches) == 1 and matches[0]["name"] == result["value"], reason)


def order_evidence(values, fields_in, draft, sources, owners, options_data):
    results = draft["field_results"]
    adjustments = []
    excerpts = []
    for name, value in values.items():
        require(benefit_field_format(name, value), f"优惠字段 {name} 格式无效")
        result = results.get(name, {})
        statement = result.get("statement", {})
        reason = f"草稿字段 {name} 缺少可核证据"
        require(result.get("has_value") is True and result.get("needs_confirmation") is False
                and result.get("issues") == [] and result.get("program_status") is None
                and compact(result.get("value")) == compact(value) and statement.get("candidates") == [], reason)
        quotes = result.get("evidence")
        if result.get("source") == MODEL_FILLED:
            # 0.6.4（G673）：模型补全的字段没有原文引文；值须与草稿一致、无待确认。补全项与依据由主路写进「自动调整」。
            require(fields_in[name].get("evidence") == [] and not fields_in[name].get("uncertainty"), reason)
            continue
        absent = (statement.get("status") == "原文未写" and "value" in statement
                  and statement["value"] is None and statement.get("evidence") == [])
        if result.get("source") == "默认规则":
            require(absent and quotes == [] and name in _DEFAULTS and _DEFAULTS[name][0] == value
                    and fields_in[name].get("evidence") == []
                    and not (name == "cancel_on_downgrade" and values["benefit_type"] == "赠送时长"), reason)
            adjustments.append(_DEFAULTS[name][1])
            continue
        require((statement.get("status") == "确定" and "value" in statement and statement.get("evidence"))
                or (absent and result.get("source") == "查表派生"), reason)
        require(isinstance(quotes, list) and bool(quotes), reason)
        if result.get("source") == "原文":
            original = statement.get("value")
            if name == "benefit_type":
                require(isinstance(original, str), reason)
                original = _normalized_value(name, original, _read_options(options_data.decode("utf-8")))
            if name in ("recharge_days", "gift_days", "watch_days", "penalty_days") and isinstance(original, dict):
                duration = Duration.model_validate(original)
                original = duration_days(duration)
                if duration.unit == "月":
                    adjustments.append(f"{name} 按 1 月 = 30 天换算")
            require(compact(original) == compact(value) and statement.get("evidence"), reason)
        else:
            require(result.get("source") == "查表派生" and name in ("packages", "company", "policy_type",
                    "policy_name", "tariff", "recharge_amount", "after_offer_package")
                    and result.get("input_fields"), reason)
        declared = []
        for quote in statement.get("evidence", []):
            span, _ = sources.locate_quote(Span.model_validate(quote["span"]), quote["text"])
            require(span is not None, reason)
            declared.append({"text": quote["text"], "span": span.model_dump(exclude_none=True)})
        if result.get("source") == "原文":
            require(declared == quotes, reason)
        else:
            require(all(q in quotes for q in declared), reason)
            check_derivation(name, value, result, draft, declared, reason)
        numeric = statement.get("value")
        if isinstance(numeric, dict) and "quantity" in numeric:
            numeric = numeric["quantity"]
        if type(numeric) in (int, float):
            require(any(complete_number_in_source(numeric, quote, sources) for quote in declared), reason)
        projected = []
        for quote in quotes:
            span = Span.model_validate(quote["span"])
            located = sources.locate(span)
            require(located is not None and receipt(quote["text"]) and
                    sources.blocks[span.source_id].text[span.start:span.end] == quote["text"], reason)
            require(not any(policy != draft["policy_id"] and intersect(located, exclusive)
                            for policy, exclusive in owners), "引文与明确归属声明矛盾")
            projected.append({"text": quote["text"], "start": located.start if located.source_id == "body" else None})
            excerpts.append((name, span, quote["text"], quote in declared))
        require(fields_in[name].get("evidence") == projected, reason)
        if name == "user_tags":
            require(all(any(q["text"] == tag and _tag_boundary(Span.model_validate(q["span"]), sources)
                            for q in quotes) for tag in value), "所选标签缺少逐字标签引文")
    return excerpts, adjustments


def order_fields(draft, sources, owners, today, options_data):
    require(draft.keys() <= _ORDER_FIELDS | {"hints", "scope", "policy_id", "policy_name_source",
            "package_tier_candidates", "field_results"}, "草稿字段无效")
    fields_in = {k: v for k, v in draft.items() if k in _ORDER_FIELDS}
    kind = fields_in.get("benefit_type", {}).get("value")
    require(kind in ("赠送时长", "升级权益", "特价优惠"), "草稿缺少有效优惠类型")
    applicability = SimpleNamespace(**{name: DraftField(value=field.get("value"),
                                    uncertainty=field.get("uncertainty")) for name, field in fields_in.items()})
    inactive, required = benefit_applicability(applicability)
    results = draft.get("field_results", {})
    adjustments = ["政策类型按用户标签判定"]
    for name in inactive:
        require(fields_in.get(name, {}).get("value") is None
                and results.get(name, {}).get("statement", {}).get("value") is None, f"优惠字段 {name} 不适用")
    for name in ("penalty_days", "first_recharge_day_only"):
        if name in results and name not in inactive and fields_in.get(name, {}).get("value") is None:
            statement = results[name]["statement"]
            require(statement.get("status") in ("确定", "原文未写") and statement["value"] is None
                    and statement["candidates"] == [] and not results[name].get("issues")
                    and results[name]["needs_confirmation"] is False,
                    f"优惠字段 {name} 适用情况待确认")
    for name in sorted(required):
        require(fields_in.get(name, {}).get("value") is not None, f"缺少优惠字段 {name}")
    cancel = "cancel_on_downgrade"
    pending = False
    result = results.get(cancel, {})
    statement = result.get("statement", {})
    if kind == "赠送时长" and statement.get("status") == "原文未写":
        require("value" in statement and statement["value"] is None and statement.get("evidence") == []
                and statement.get("candidates") == [] and result.get("evidence") == []
                and result.get("issues") == ["downgrade_confirmation"] and result.get("needs_confirmation") is True
                and result.get("value") is None and result.get("has_value") is False
                and cancel in fields_in and fields_in[cancel].get("value") is None
                and not fields_in[cancel].get("evidence") and not (fields_in[cancel].get("uncertainty") or {}).get("candidates"),
                "降包用户取消优惠尚待核对")
        pending = True
        fields_in.pop(cancel, None)
        adjustments.append("降包用户取消优惠待确认，请选择是或否")
    # 先保留 X5 共同字段、标签与包行原有的拒绝顺序。
    values = draft_values(fields_in, order_entry=True)
    for name in sorted(required | {"benefit_type", "policy_type", "trigger_once", "repeat_bonus",
                                   "effective_multiplier", "maintain_mutual_exclusion_group"}):
        require(name in values, f"草稿缺少必填字段 {name}")
    require(pending or values.get(cancel) in ("是", "否"), "降包用户取消优惠待确认")
    require(values["maintain_mutual_exclusion_group"] == "是", "互斥组须为是，交人工确认")
    require(values["policy_type"] == "定向政策", "政策类型与用户标签不一致")
    require(values["trigger_once"] == "否" and values["repeat_bonus"] in ("是", "否")
            and type(values["effective_multiplier"]) in (float, int) and values["effective_multiplier"] == 1,
            "触发次数、多买多送或生效倍数须人工确认")
    excerpts, hints = order_evidence(values, fields_in, draft, sources, owners, options_data)
    adjustments.extend(hints)
    # #221 S-1-6：解析侧新增的提示（政策名取自标签、罚停留空、节目包归一 / 展开 / 别名等）并入「自动调整」。
    adjustments.extend(hint for hint in parse_adjustments(draft.get("hints")) if hint not in adjustments)
    original = calendar_date(values["start_date"], "草稿开始日期无效")
    effective = effective_start_date(original, today)
    require(effective.isoformat() <= values["end_date"], "开始日期调整后晚于结束日期")
    if effective != original:
        adjustments.append(f"开始日期由 {original} 调整至 {effective}")
    values["start_date"] = effective.isoformat()
    return values, inactive, adjustments, excerpts, pending


def draft_values(draft, *, order_entry=False):
    require(isinstance(draft, dict) and draft.keys() <= (_ORDER_FIELDS if order_entry else _DRAFT_FIELDS), "草稿字段无效")
    values = {}
    for key, field in draft.items():
        require(isinstance(field, dict) and "value" in field, "草稿取值结构无效")
        require(field.get("uncertainty") is None, f"草稿字段 {key} 待确认，需人工")
        if field["value"] is not None:
            values[key] = field["value"]
    common = ("policy_name", "start_date", "end_date", "user_scope") if order_entry else _VARIABLE
    require(all(key in values for key in (*common, "user_tags", "packages", "company")), "草稿缺少必填字段")
    require(receipt(values["user_scope"]), "草稿用户范围格式无效，需人工")
    name = values["policy_name"]
    require(valid_policy_name(name), "草稿政策名称格式无效")
    for key in ("start_date", "end_date"):
        calendar_date(values[key], "草稿日期格式无效")
    require(values["start_date"] <= values["end_date"], "草稿开始日期晚于结束日期")
    require(all(type(values[key]) is int and values[key] >= 0 for key in ("recharge_days", "gift_days") if key in values),
            "草稿充值或赠送天数无效")
    tags = values["user_tags"]
    require(isinstance(tags, list) and all(receipt(tag) for tag in tags) and len(set(tags)) == len(tags),
            "草稿用户标签格式无效")
    require(bool(tags), "用户标签为空，需人工")
    packages = values["packages"]
    require(isinstance(packages, list) and bool(packages) and all(
        isinstance(row, dict) and set(row) == {"current_package", "gift_package"}
        and receipt(row["current_package"]) and (row["gift_package"] is None or receipt(row["gift_package"]))
        for row in packages
    ), "草稿节目包格式无效")
    require(len({draft_package_names(row) for row in packages}) == len(packages),
            "节目包行重复，需人工")
    return values


def unpack_array(value):
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = decode(value)
    require(isinstance(value, list), "数组单元格格式无效")
    return value


def plain_cell(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return compact(value)


def relation_item(item, target, source):
    if isinstance(item, dict):
        # 官方读接口与网页写接口可能使用不同的记录 ID 键。
        require(not (target in item and source in item and item[target] != item[source]),
                "关联单元格标识不一致")
        item = item.get(target, item.get(source))
    require(receipt(item), "关联单元格标识缺失")
    return {target: item}


def subtable_rows(value, *, metadata=()):
    result = []
    for row in unpack_array(value):
        if isinstance(row, list):
            require(all(isinstance(cell, dict) and receipt(cell.get("controlId")) and "value" in cell
                        for cell in row), "子表单元格格式无效")
            row_values = {cell["controlId"]: cell["value"] for cell in row}
            require(len(row_values) == len(row), "子表含重复字段")
            row = row_values
        require(isinstance(row, dict), "子表行格式无效")
        result.append({key: value for key, value in row.items() if key not in metadata})
    return result


def encode_cell(value, spec):
    kind = spec["type"]
    if kind not in _ARRAY:
        return plain_cell(value)
    if kind == 34:
        children = spec["children"]
        result = []
        for row in subtable_rows(value, metadata=spec.get("row_metadata", [])):
            require(row.keys() == children.keys(), "子表模板字段与类型配置不一致")
            result.append([{"controlId": key, "value": encode_cell(row[key], child)}
                           for key, child in children.items()])
        return compact(result)
    items = unpack_array(value)
    if kind in _SELECT:
        if kind != 10 and items and isinstance(items[0], dict):
            key, _ = single_option(items, "选项单元格格式无效")
            items = [key]
        require(all(receipt(item) for item in items) and (kind == 10 or len(items) <= 1),
                "选项单元格格式无效")
    elif kind == 29:
        items = [relation_item(item, "sid", spec.get("relation_id_key", "rowid")) for item in items]
    else:
        items = [relation_item(item, "accountId", spec.get("member_id_key", "accountId")) for item in items]
    return compact(items)


def equivalent(left, right, spec):
    kind = spec["type"]
    if kind in (6, 8) and left and right:
        try:
            return Decimal(left) == Decimal(right)
        except InvalidOperation:
            return False
    if kind == 15 and left and right:
        try:
            def midnight(value):
                parsed = datetime.fromisoformat(value)
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=_PLATFORM_TZ)
            return midnight(left) == midnight(right)
        except ValueError:
            return False
    if kind in (10, 26, 29):
        return sorted(map(compact, decode(left))) == sorted(map(compact, decode(right)))
    if kind == 34:
        expected, observed = subtable_rows(left), subtable_rows(right)
        return len(expected) == len(observed) and all(
            equivalent(row[key], actual[key], child)
            for row, actual in zip(expected, observed)
            for key, child in spec["children"].items()
        )
    return left == right


def normalize_template_name(value):
    return None if value is None else re.sub(r"[ _]+", "_", value.strip().casefold())


def draft_package_names(row):
    return normalize_template_name(row["current_package"]), normalize_template_name(row["gift_package"])


def relation_package_names(row, spec, *, raw=False):
    """子表关联行的（当前包, 受赠包）名：默认归一后（比对用）；raw=True 时为原显示名（0.9.0 多包展开交模型用）。"""
    def name(mapping):
        value = row[mapping["control"]]
        if value is None or value == "" or value == [] or value == "[]":
            return None
        path = mapping["name_path"]
        try:
            if path and isinstance(value, str):
                value = decode(value)
            value = at(value, path)
        except (ValueError, KeyError, TypeError, IndexError):
            raise Stop("节目包与模板不同，需人工") from None
        require(receipt(value), "节目包与模板不同，需人工")
        return value if raw else normalize_template_name(value)

    return name(spec["current"]), name(spec["gift"])


def matching_package_rows(rows, spec, packages):
    by_names = {}
    children = spec["children"]
    for row in rows:
        require(children.keys() <= row.keys(), "节目包关联行缺少已登记的子控件，需人工")
        names = relation_package_names(row, spec)
        by_names.setdefault(names, []).append(row)

    selected = []
    for package in packages:
        matches = by_names.get(draft_package_names(package), [])
        require(len(matches) == 1, "节目包与模板不同，需人工")
        row = matches[0]
        selected.append(row)
    return selected


def select_package_rows(rows, spec, packages):
    return [[{"controlId": key, "value": row[key] if isinstance(row[key], str) else encode_cell(row[key], child)}
             for key, child in spec["children"].items()] for row in matching_package_rows(rows, spec, packages)]


def select_tag_ids(rows, name_keys, tags):
    by_name = {}
    for row in rows:
        names = {normalize_template_name(row[key]) for key in name_keys if receipt(row.get(key))}
        for name in names:
            by_name.setdefault(name, []).append(row["rowId"])

    selected = []
    for tag in tags:
        matches = by_name.get(normalize_template_name(tag), [])
        require(len(matches) == 1, "用户标签与模板不同，需人工")
        selected.append(matches[0])
    require(len({record_id.lower() for record_id in selected}) == len(selected),
            "不同用户标签对应同一条记录，需人工")
    return selected


def relation_list_matches(cell, rows):
    if len(cell) != len(rows):
        return False
    if not all(isinstance(item, dict) and item.keys() <= {"sid", "name"}
               and receipt(item.get("sid")) for item in cell):
        return False
    if not all(isinstance(row, dict) and receipt(row.get("rowId")) for row in rows):
        return False
    sids = {item["sid"].casefold() for item in cell}
    return len(sids) == len(cell) and sids == {row["rowId"].casefold() for row in rows}


def template_relation_rows(cells, control, read_relations, label):
    count = cells[control]
    error = f"模板{label}字段计数与关联行总数不一致，需人工"
    if isinstance(count, list):
        rows = read_relations(control)
        require(relation_list_matches(count, rows), error)
        return rows
    require(type(count) is int and 0 <= count, error)
    rows = read_relations(control)
    require(count == len(rows), error)
    return rows


def select_company_id(rows, spec, display_name):
    error = "公司显示名不确定，需人工核对"
    key = spec.get("display_name_key")
    require(receipt(key) and receipt(display_name) and all(
        isinstance(row, dict) and uuid_record(row.get("rowId")) and receipt(row.get(key)) for row in rows
    ), error)
    matches = [row["rowId"] for row in rows if row[key] == display_name]
    require(matches, "公司显示名不确定，模板可读关联中无同名公司，需人工核对")
    require(len(matches) == 1, error)
    return matches[0]


def cell_schema(fields_config, skip):
    require(isinstance(fields_config, dict) and isinstance(skip, list)
            and all(isinstance(key, str) for key in skip) and set(skip) <= fields_config.keys(),
            "字段类型或回读跳过配置无效")
    draft_controls = {}
    for control, spec in fields_config.items():
        require(receipt(control) and control not in _OFFICIAL_METADATA
                and receipt(spec["label"]) and type(spec["type"]) is int and spec["type"] > 0,
                "字段类型配置无效")
        if spec["type"] == 34:
            children = spec["children"]
            require(isinstance(children, dict) and bool(children) and all(
                receipt(child_id) and child_id not in _OFFICIAL_METADATA and not child_id.startswith("_")
                and type(child["type"]) is int and child["type"] > 0
                and child["type"] != 34 for child_id, child in children.items()
            ), "子表字段类型配置无效")
            metadata = spec.get("row_metadata", [])
            require(isinstance(metadata, list) and all(receipt(key) for key in metadata)
                    and not (set(metadata) & children.keys()), "子表元数据配置无效")
        key = spec.get("draft")
        if key is not None:
            require(key in _DRAFT_FIELDS and key not in draft_controls, "草稿与模板字段映射不唯一")
            draft_controls[key] = control
    require(set(_VARIABLE + _TEMPLATE_CHECKS) <= draft_controls.keys(), "草稿与模板字段映射不全")
    require(all(draft_controls[key] not in skip
                for key in (*_VARIABLE, "approval_url", "user_tags", "packages", "company")),
            "不可跳过建单关键字段的回读")
    expected_types = {"user_tags": {29}, "packages": {34}}
    require(all(fields_config[draft_controls[key]]["type"] not in _ARRAY
                for key in (*_VARIABLE, "approval_url")), "草稿标量字段的控件类型无效")
    require(all(fields_config[draft_controls[key]]["type"] in kinds
                for key, kinds in expected_types.items()), "关键字段的控件类型无效")
    require(fields_config[draft_controls["company"]]["type"] not in _ARRAY - {29}, "公司控件类型无效")
    packages = fields_config[draft_controls["packages"]]
    require(all(packages[key]["control"] in packages["children"] for key in ("current", "gift")),
            "节目包名称控件须在已登记的子控件中")
    return draft_controls


def draft_cell(value, spec):
    options = spec.get("draft_values")
    if options is not None:
        # 选项名、成员名等业务值采用私有配置的确定映射。
        key = compact(value)
        require(key in options, f"字段 {spec['label']} 缺少草稿值映射，需人工")
        value = options[key]
    elif spec["type"] in _ARRAY and spec["type"] != 34:
        raise Stop(f"字段 {spec['label']} 缺少草稿值映射，需人工")
    return encode_cell(value, spec)


def verified_array_cell(template, value, spec):
    reason = f"字段 {spec['label']} 的模板显示名、标识或写入值不一致"
    try:
        # 一个卡片显示值只授权一个选项或关联对象。子表须能定位唯一关联子控件。
        field = spec
        if field["type"] == 34:
            row, = subtable_rows(template, metadata=spec.get("row_metadata", []))
            child, = spec["children"]
            require(row.keys() == {child}, reason)
            field = spec["children"][child]
            require(field["type"] in (26, 29), reason)
            template = row[child]
        entry, = unpack_array(template)
        require(isinstance(entry, dict), reason)
        kind = field["type"]
        if kind == 10:
            key, label = single_option([entry], reason)
            id_key = None
        else:
            id_key = "sid" if kind == 29 else "accountId"
            source = (field.get("relation_id_key", "rowid") if kind == 29
                      else field.get("member_id_key", "accountId"))
            key = relation_item(entry, id_key, source)[id_key]
            label = entry.get(field.get("display_name_key", "name"))
        require(label == str(value), reason)
        selected = [key]
        if spec["type"] == 34:
            selected = [{child: selected}]
        expected = encode_cell(selected, spec)
        mapping = spec.get("draft_values")
        require(isinstance(mapping, dict) and draft_cell(value, spec) == expected, reason)
        for other, mapped in mapping.items():
            if other == compact(value):
                continue
            cells = [mapped]
            if spec["type"] == 34:
                cells = [row[child] for row in subtable_rows(mapped)]
            for cell in cells:
                for item in decode(encode_cell(cell, field)):
                    other_id = item[id_key] if id_key else item
                    require(other_id.casefold() != key.casefold(), reason)
        return expected
    except (Stop, KeyError, TypeError, ValueError, AttributeError):
        raise Stop(reason) from None


def fixed_cells(config, schema, draft_controls):
    fixed = config.get("fixed")
    official = config["official"]
    status_control = official["status_control"]
    applicant = config.get("applicant_control")
    require(receipt(applicant) and applicant != status_control, "固定申请人控件配置无效")
    expected = {status_control, applicant}
    protected = {draft_controls[key] for key in (*_VARIABLE, "approval_url", "company")}
    require(isinstance(fixed, dict) and fixed.keys() == expected and expected <= schema.keys()
            and not (expected & protected), "固定字段配置无效")
    require(schema[status_control]["type"] in _SELECT, "固定政策状态配置无效")
    encoded = {control: encode_cell(value, schema[control]) for control, value in fixed.items()}
    state = unpack_array(encoded[status_control])
    status_map = official["status_map"]
    require(len(state) == 1 and status_map.get(encoded[status_control], status_map.get(state[0])) == _NEW,
            "固定政策状态须为新建")
    require(schema[applicant]["type"] == 26
            and len(unpack_array(encoded[applicant])) == 1, "固定申请人须为单个成员")
    return encoded


def assemble(values, template_cells, config, read_relations, *, is_test, array_controls=()):
    controls, summary, _ = assemble_controls(values, template_cells, config, read_relations,
                                             is_test=is_test, array_controls=array_controls)
    return controls, summary


def assemble_controls(values, template_cells, config, read_relations, *, is_test, array_controls=(), web_fields=None,
                      approval_url=None):
    """approval_url 只供 #154 正式单传入本批存档链接；X5 测试单不传，仍照抄模板链接。"""
    schema = config["fields"]
    draft_controls = cell_schema(schema, config["readback_skip"])
    require(is_test is True or (is_test is False and approval_url is not None), "正式单不得照抄任务审批链接，需人工")
    require(approval_url is None or is_test is False, "测试单不得改写任务审批链接")
    fixed = fixed_cells(config, schema, draft_controls)
    tag_control = draft_controls["user_tags"]
    company_control = draft_controls["company"]
    require(isinstance(template_cells, dict)
            and schema.keys() - fixed.keys() <= template_cells.keys(),
            "模板字段不全")
    approval_link = template_cells[draft_controls["approval_url"]] if approval_url is None else approval_url
    require(receipt(approval_link) and urlsplit(approval_link).scheme in ("http", "https")
            and bool(urlsplit(approval_link).hostname), "模板任务审批链接缺失或无效")
    require(approval_url is None or urlsplit(approval_url).scheme == "https", "本批存档链接无效，停单")
    country = config["template"]["country"]
    country_control = country["control"]
    require(country_control not in (draft_controls[key] for key in (*_VARIABLE, "user_tags", "packages", "company")),
            "模板国家绑定无效")
    require(encode_cell(country["value"], schema[country_control])
            == encode_cell(template_cells.get(country_control), schema[country_control]),
            "模板国家与登记不一致")
    require(encode_cell(country["value"], schema[country_control]) not in ("", "[]")
            and (country_control not in fixed
                 or fixed[country_control] == encode_cell(country["value"], schema[country_control])),
            "模板国家绑定无效")

    company = values.get("company")
    require(receipt(company), "公司显示名不确定，需人工核对")
    company_spec = schema[company_control]
    company_row = None
    if company_spec["type"] == 29:
        rows = template_relation_rows(template_cells, company_control, read_relations, "公司")
        company_id = select_company_id(rows, company_spec, company)
        company_row, = [row for row in rows if row["rowId"] == company_id]
        company_value = encode_cell([company_id], company_spec)
    else:
        require(template_cells[company_control] == company, "公司显示名不确定，需人工核对")
        company_value = encode_cell(company, company_spec)

    for key in values.keys() - set((*_VARIABLE, "packages", "user_tags", "company")):
        control = draft_controls.get(key)
        require(control is not None, f"草稿字段 {key} 无法核对模板，需人工")
        if control in fixed:
            continue
        spec = schema[control]
        require(equivalent(draft_cell(values[key], spec), encode_cell(template_cells[control], spec), spec),
                f"字段 {spec['label']} 与模板不同，需人工")
    package_control = draft_controls["packages"]
    package_rows = template_relation_rows(template_cells, package_control, read_relations, "节目包")
    packages = select_package_rows(package_rows, schema[package_control], values["packages"])
    tag_rows = template_relation_rows(template_cells, tag_control, read_relations, "用户标签")
    tag_ids = select_tag_ids(tag_rows, config["official"]["tag_relation"]["name_keys"], values["user_tags"])

    if web_fields is None:
        require("web_rules" not in config.get("order_snapshot", {})
                and not any(spec["label"] in WEB_TYPES for spec in schema.values()), "网页字段缺少公式依据")
    web = web_fields(company_row, packages) if web_fields is not None else {}
    controls, summary = [], []
    for control, spec in schema.items():
        key = spec.get("draft")
        if control in web:
            source, encoded = "网页公式", web[control][0]
        elif control in fixed:
            source, encoded = "固定值", fixed[control]
        elif approval_url is not None and control == draft_controls["approval_url"]:
            source, encoded = "本批存档", encode_cell(approval_url, spec)
        elif control == tag_control:
            source, encoded = "草稿", encode_cell(tag_ids, spec)
        elif control == package_control:
            source, encoded = "模板", compact(packages)
        elif control == company_control:
            source, encoded = ("草稿" if company_row is not None else "模板"), company_value
        elif key in _VARIABLE:
            source, encoded = "草稿", encode_cell(values[key], spec)
        elif control in array_controls:
            reason = f"字段 {spec['label']} 的模板单元格无效"
            try:
                cell = template_cells[control]
                if spec["type"] == 10:
                    key, _ = single_option(unpack_array(cell), reason)
                    cell = [key]
                source, encoded = "模板", encode_cell(cell, spec)
            except (Stop, KeyError, TypeError, ValueError):
                raise Stop(reason) from None
        else:
            source, encoded = "模板", encode_cell(template_cells[control], spec)
        controls.append({"controlId": control, "type": spec["type"], "value": encoded})
        summary.append({"字段名": spec["label"], "类型": spec["type"], "来源": source,
                        "值指纹": digest(encoded.encode())[:12]})
    return controls, summary, web


def price_plan_name(encoded, package_spec):
    field = package_spec["children"][package_spec["price_plan_control"]]
    if field["type"] in _ARRAY:
        # 实际关联或选项编码与经配置核实的业务全名逐项对应。
        display = field.get("business_names", {}).get(encoded)
    else:
        display = encoded
    require(receipt(display) and not uuid_record(display), "当前节目包价格计划缺少业务名称")
    return display


@dataclass(frozen=True)
class VerifiedOrderRows:
    values: dict
    config: dict
    cells: dict
    relations: dict
    plan_names: dict
    sources: dict


def verified_order_rows(api, config, evidence, values, cells, relations, catalog_rate, clock):
    """候选只用于定位和比对；后续公式、显示值与编码使用详情投影。"""
    platform_sources = {}
    values = values.copy()
    snapshot = config["order_snapshot"].copy()
    rules = snapshot["web_rules"]
    missing = WEB_TYPES.keys() - rules.keys()
    require(not missing, "缺少网页字段公式：" + "、".join(sorted(missing)))
    require(evidence.get("web_rules_sha256") == digest(compact(rules).encode()), "网页字段公式登记未确认")
    fields = config["fields"]
    controls = {field["draft"]: key for key, field in fields.items() if "draft" in field}
    reason = "所选平台行与登记或模板不一致"

    def bind(key, read):
        if key not in platform_sources:
            platform_sources[key] = (read(), read)
        return platform_sources[key][0]

    def detail(action, row_id, keys, *, listed=False):
        scope = evidence[action + "_scope"]
        return bind((action, row_id), lambda: api.scoped_row(action, scope, keys, row_id, listed=listed))

    company_key = controls["company"]
    company_spec = fields[company_key]
    company_id = select_company_id(relations[company_key], company_spec, values["company"])
    company = detail("company_rows", company_id, {"name", "number"})
    linked, = [r for r in relations[company_key] if r["rowId"] == company_id]
    number = snapshot["web_rules"]["companyId"]["column"]
    require(company["name"] == linked[company_spec["display_name_key"]]
            and compact(company["number"]) == compact(linked[number]), reason)
    values["company"] = company["name"]
    verified = {**relations, company_key: [{**r, "rowId": company["id"], company_spec["display_name_key"]: company["name"],
                                             number: company["number"]} if r is linked else r for r in relations[company_key]]}

    tag_key = controls["user_tags"]
    tag_keys = config["official"]["tag_relation"]["name_keys"]
    tag_ids = select_tag_ids(relations[tag_key], tag_keys, values["user_tags"])
    tag_scope = evidence["tag_scope"]
    selected = [{"sid": row_id} for row_id in tag_ids]
    bind("tags", lambda: api.verified_tag_version(tag_scope, values["user_tags"], selected, clock))
    tags = []
    for name, row_id in zip(values["user_tags"], tag_ids, strict=True):
        row = bind(("tag", row_id), lambda row_id=row_id: api.tag_facts(tag_scope, row_id))
        facts = [f for f in snapshot["tags"] if f["id"].lower() == row_id.lower()]
        require(facts and all(all(compact(f[k]) == compact(row[k]) for k in row) for f in facts)
                and row["name"] == name and row["complete"] is True and type(row["shadow"]) is bool, reason)
        alias_names = {normalize_template_name(r.get(k)) for r in relations[tag_key] if r["rowId"] == row_id
                       for k in tag_keys if receipt(r.get(k))}
        require(all(f["id"] == row_id for f in snapshot["tags"] if normalize_template_name(f["name"]) in alias_names)
                and (row["shadow"] or not any(n.endswith("_image") for n in alias_names)), reason)
        tags.append(row)
    snapshot["tags"] = tags
    values["user_tags"] = [row["name"] for row in tags]
    for row in tags:
        require(any(r["rowId"] == row["id"] and any(r.get(k) == row["name"] for k in tag_keys)
                    for r in relations[tag_key]), reason)
    verified[tag_key] = [{"rowId": row["id"], tag_keys[0]: row["name"]} for row in tags]
    # 原始模板关联计数仍须先验；只替换已选行。
    verified[tag_key].extend(r for r in relations[tag_key] if r["rowId"] not in tag_ids)

    rates = bind("tariff_index", lambda: api.current_tariffs(evidence["tariffs_scope"]))
    registered = sorted(snapshot["tariffs"], key=compact)
    require(compact(rates) == compact(registered), reason)
    package_key = controls["packages"]
    spec = fields[package_key]
    price = spec["price_plan_control"]
    price_field = spec["children"][price]
    packages = []
    selected_rates = []
    plan_names = {}
    verified[package_key] = list(relations[package_key])
    for package, linked in zip(values["packages"], matching_package_rows(relations[package_key], spec, values["packages"]), strict=True):
        pair = {}
        projected = linked.copy()
        for role in ("current", "gift"):
            child = spec[role]["control"]
            raw = linked[child]
            item, = unpack_array(raw)
            row_id = relation_item(item, "sid", spec["children"][child].get("relation_id_key", "rowid"))["sid"]
            product = detail("products", row_id, {"name"})
            require(product["name"] == at(unpack_array(raw), spec[role]["name_path"]) == package[role + "_package"], reason)
            pair[role + "_package"] = product["name"]
            projected[child] = [{"sid": product["id"], "name": product["name"]}]
        encoded = encode_cell(linked[price], price_field)
        name = price_plan_name(encoded, spec)
        if price_field["type"] == 29:
            # G447：恢复 76bedd4 的单值检查，价格计划关联只能有一条，不得只取第一条。
            items = unpack_array(linked[price])
            require(len(items) == 1 and isinstance(items[0], dict), reason)
            plan_id = decode(encoded)[0]["sid"]
            require(uuid_record(plan_id) and items[0].get("name") == name, reason)
        else:
            column = spec["price_plan_id_column"]
            require(receipt(column) and column not in spec["children"] and column not in _OFFICIAL_METADATA, reason)
            plan_id = linked[column]
            if price_field["type"] in _ARRAY:
                require(price_field["type"] in _SELECT and single_option(unpack_array(linked[price]), reason)[1] == name, reason)
        plan = detail("plans", plan_id, {"name"})
        require(plan["name"] == name, reason)
        if price_field["type"] == 29:
            projected[price] = [{"sid": plan["id"], "name": plan["name"]}]
        elif price_field["type"] not in _ARRAY:
            projected[price] = plan["name"]
        require(plan_names.setdefault(encoded, plan["name"]) == plan["name"], reason)
        ref = values.get("tariff") if values.get("amount_mode") == "节目包资费" else None
        candidates = [r for r in rates if r["price_plan_id"] == plan["id"] and r["package"] == pair["current_package"]
                      and r["start"] <= values["start_date"] <= r["end"] and (not ref or r["unit"] == ref["unit"])]
        require(len(candidates) == 1, "所选计划无唯一有效资费")
        candidate, = candidates
        rate = detail("tariffs", candidate["id"], set(candidate) - {"id"}, listed=True)
        require(calendar_date(rate["start"], reason) <= date.fromisoformat(values["start_date"])
                <= calendar_date(rate["end"], reason) and receipt(rate["version"]), reason)
        require(compact(rate) == compact(candidate) and rate["price_plan"] == plan["name"]
                and type(rate["amount"]) in (int, float) and rate["amount"] >= 0, reason)
        require(type(rate["cycle"]) is int and snapshot["web_rules"]["billingCycle"]["cycles"].get(rate["unit"]) == rate["cycle"],
                "当前资费计费周期不一致")
        if rate not in selected_rates:
            selected_rates.append(rate)
        verified[package_key][verified[package_key].index(linked)] = projected
        packages.append(pair)
    values["packages"] = packages
    snapshot["tariffs"] = selected_rates
    if values.get("amount_mode") == "节目包资费":
        require(len(selected_rates) == 1, "关联资费不唯一")
        rate, = selected_rates
        ref = {"base_package": rate["package"], **{k: rate[k] for k in ("price_plan", "unit", "version")}}
        require(ref == values["tariff"] and catalog_rate.amount == rate["amount"]
                and catalog_rate.valid_from.isoformat() == rate["start"] and catalog_rate.valid_until is not None
                and catalog_rate.valid_until.isoformat() == rate["end"], reason)
        amount = tariff_amount(rate["amount"], values["tariff_multiplier"])
        require(amount == values["recharge_amount"], reason)
        values.update(tariff=ref, recharge_amount=amount)
        control = controls["tariff"]
        field = fields[control]
        child = None
        relation = field
        if field["type"] == 34:
            child, = field["children"]
            relation = field["children"][child]
        require(relation["type"] == 29, reason)
        entry = {"sid": rate["id"], relation.get("display_name_key", "name"): str(ref)}
        linked_rate = [{child: [entry]}] if child is not None else [entry]
        require(verified_array_cell(cells[control], ref, field) == encode_cell(linked_rate, field), reason)
        amount_key = controls["recharge_amount"]
        amount_field = fields[amount_key]
        require(amount_field["type"] in (6, 8) and equivalent(encode_cell(cells[amount_key], amount_field),
                encode_cell(amount, amount_field), amount_field), reason)
        cells = {**cells, control: linked_rate, amount_key: amount}

    scope = evidence["concurrent_scope"]
    candidates = bind("concurrent", lambda: api.concurrent_rows(evidence["concurrent_scope"]))
    facts = snapshot["concurrent_policies"]
    require(candidates == sorted(facts["rows"], key=lambda r: r["id"]), reason)
    policies = []
    for candidate in candidates:
        if candidate["company"] == values["company"] and candidate["end"] >= values["start_date"]:
            row_id = candidate["id"]
            def read_policy(row_id=row_id):
                row = api.detail(api.read(row_id), row_id)
                return {"id": row["rowId"], **{k: row[col] for k, col in scope["columns"].items()}}
            policy = bind(("policy", row_id), read_policy)
            require(compact(policy) == compact(candidate), reason)
            policies.append(policy)
        else:
            policies.append(candidate)
    snapshot["concurrent_policies"] = {**facts, "rows": policies}
    if values["benefit_type"] == "升级权益" and values["after_offer"] == "指定节目包":
        task_id = snapshot["upgrade_task_id"]
        column = snapshot["web_rules"]["升包执行任务状态值"]["column"]
        task = bind(("task", task_id), lambda: api.current_task(evidence["tasks_scope"], task_id, column))
        current = {"id": task["id"], "company": task["company"], "package": task["package"], column: task["status"]}
        require([r for r in snapshot["upgrade_tasks"] if r["id"] == task_id] == [current], reason)
        require(current["package"] == values["after_offer_package"] and current["company"] == values["company"], reason)
        snapshot["upgrade_tasks"] = [current]
        target = controls["after_offer_package"]
        field = fields[target]
        name = current["package"]
        if field["type"] in (29, 34):
            encoded = verified_array_cell(cells[target], name, field)
            child = None
            relation = field
            if field["type"] == 34:
                child, = field["children"]
                relation = field["children"][child]
                encoded = subtable_rows(encoded)[0][child]
            require(relation["type"] == 29, reason)
            product = detail("products", decode(encoded)[0]["sid"], {"name"})
            require(product["name"] == name, reason)
            entry = {"sid": product["id"], relation.get("display_name_key", "name"): product["name"]}
            cells = {**cells, target: [{child: [entry]}] if child else [entry]}
        elif field["type"] not in _ARRAY:
            require(cells[target] == name, reason)
            cells = {**cells, target: name}
        values["after_offer_package"] = name
    applicant = config["applicant_control"]
    member, = unpack_array(cells[applicant])
    require(encode_cell([member], fields[applicant]) == encode_cell(config["fixed"][applicant], fields[applicant]),
            "申请人成员与官方记录不一致")
    require(member["name"] == snapshot["member_names"].get(member["accountId"]), reason)
    snapshot["member_names"] = {member["accountId"]: member["name"]}
    require(config["fixed"].keys() == {applicant, config["official"]["status_control"]}, reason)
    status = config["official"]["status_control"]
    option, _ = single_option(unpack_array(cells[status]), "新建状态选项未确认")
    require(encode_cell(config["fixed"][status], fields[status]) == encode_cell([option], fields[status]), reason)
    config = {**config, "order_snapshot": snapshot, "fixed": {applicant: [member], status: [option]}}
    return VerifiedOrderRows(values, config, cells, verified, plan_names, platform_sources)


def project_web_fields(config, evidence, values, company_row, template, clock):
    snapshot = config["order_snapshot"]
    rules = snapshot.get("web_rules")
    fields = config["fields"]
    require(isinstance(rules, dict), "缺少网页公式定义")
    missing = WEB_TYPES.keys() - rules.keys()
    require(not missing, "缺少网页字段公式：" + "、".join(sorted(missing)))
    require(rules.keys() == WEB_TYPES.keys() and evidence.get("web_rules_sha256") == digest(compact(rules).encode()),
            "网页字段公式登记未确认")
    by_draft = {spec["draft"]: key for key, spec in fields.items() if "draft" in spec}
    company = by_draft["company"]
    company_spec = fields[company]
    require(company_row is not None and company_spec["type"] == 29, "网页字段 companyId 缺少已核实的公司关联")
    package = by_draft["packages"]
    spec = fields[package]
    price = spec.get("price_plan_control")
    require(price in spec["children"] and price not in {spec[role]["control"] for role in ("current", "gift")},
            "当前节目包价格计划列未确认")
    displays = {}
    for name, kind in WEB_TYPES.items():
        rule = rules[name]
        reason = f"网页字段 {name} 的定义、绑定或来源未确认"
        require(isinstance(rule, dict) and receipt(rule.get("control")), reason)
        control = rule["control"]
        spec = fields.get(control, {})
        require(rule.get("formula") == name and spec.get("label") == name and spec.get("type") == kind
                and "draft" not in spec and control not in config["fixed"]
                and control not in config["readback_skip"] and control != config["template"]["country"]["control"]
                and sum(field["label"] == name for field in fields.values()) == 1, reason)
        try:
            if name == "升包执行任务状态值" and values["benefit_type"] == "升级权益" and values["after_offer"] == "指定节目包":
                require(uuid_record(snapshot.get("upgrade_task_id")) and receipt(rule.get("column"))
                        and rule["column"] not in _OFFICIAL_METADATA, reason)
            if name == "companyId":
                require(receipt(rule.get("column"))
                        and rule["column"] not in _OFFICIAL_METADATA | {company_spec["display_name_key"]}, reason)
            value = web_value(name, rule, values, company_row, snapshot)
            display = value
            if name == "标签与适用条件关系":
                option = rule["default"]
                key, display = single_option(unpack_array(template[control]), reason)
                require((key, display) == (option["key"], option["value"]), reason)
                value = [key]
            if name == "同期有效优惠政策":
                require(set(spec["children"]) == {rule.get("child")} and spec["children"][rule["child"]]["type"] == 29,
                        reason)
                facts = snapshot["concurrent_policies"]
                candidates = facts["rows"]
                cutoff = utc(facts["as_of"])
                require(cutoff.timestamp() <= clock() < utc(facts["valid_until"]).timestamp()
                        and type(facts["total"]) is int and facts["total"] == len(candidates)
                        and all(uuid_record(row["id"]) and utc(row["created_at"]) <= cutoff
                                and receipt(row["company"]) for row in candidates)
                        and len({row["id"].lower() for row in candidates}) == len(candidates), reason)
                titles = {row["id"]: row["name"] for row in candidates}
                display = [titles[row[rule["child"]][0]] for row in value]
                require(all(receipt(title) for title in display), reason)
            encoded = encode_cell(value, spec)
        except CredentialConflict:
            raise
        except (ValueError, TypeError, KeyError, IndexError, Stop):
            raise Stop(reason) from None
        displays[control] = (encoded, display)
    return displays


def request_display(payload, config, values, inactive, summary, web, plan_names, approved):
    """使用将要交接的请求生成展示。数组值仅显示已核对的业务名。"""
    snapshot = config["order_snapshot"]
    proofs = snapshot.get("template_sources", {})
    by_label = {item["字段名"]: item["来源"] for item in summary}
    lines = []
    for cell in decode(payload)["receiveControls"]:
        key, encoded = cell["controlId"], cell["value"]
        spec = config["fields"][key]
        name = spec.get("draft")
        label = spec["label"]
        reason = f"字段 {label} 缺少可展示的业务值或适用依据"
        source = by_label[label]
        if key in web:
            web_value_encoded, display = web[key]
            require(web_value_encoded == encoded, reason)
            source = "网页公式与本条已核来源"
        elif name == "packages":
            rows = subtable_rows(encoded)
            display = []
            price = spec["price_plan_control"]
            for row, pair in zip(rows, values["packages"], strict=True):
                parts = [pair["current_package"], pair["gift_package"], "价格计划 " + plan_names[row[price]]]
                for child in row.keys() - {spec["current"]["control"], spec["gift"]["control"], price}:
                    definition = spec["children"][child]
                    require(receipt(definition.get("label")) and definition["type"] not in _ARRAY, reason)
                    parts.append(definition["label"] + " " + row[child])
                display.append(" / ".join(parts))
            source = "已核草稿、目录与模板关联，按行顺序"
        elif name in values:
            display = values[name]
            source = "已核草稿与请求"
        elif name in inactive:
            require(encoded == encode_cell(None, spec), reason)
            display, source = "空", values["benefit_type"] + "不适用"
        elif key == config["official"]["status_control"]:
            display = approved[key][0]
        elif key == config["applicant_control"]:
            display = snapshot.get("member_names", {}).get(decode(encoded)[0]["accountId"])
            require(receipt(display), reason)
        elif name == "approval_url" or key == config["template"]["country"]["control"]:
            display = encoded
        else:
            proof = proofs.get(key, {})
            require(proof.get("label") == label and proof.get("type") == spec["type"]
                    and proof.get("source") in ("模板复制", "工作流回填") and spec["type"] not in _ARRAY, reason)
            display, source = encoded, proof["source"]
        if isinstance(display, list):
            display = "、".join(str(item) for item in display)
        lines.append(f"{label}：{display if display not in ('', None) else '空'}（{source}）")
    for tag in snapshot["tags"]:
        kind = "影子" if tag["shadow"] else "普通"
        lines.append(f"已核标签：{tag['name']}，{kind}，申请已完成，截止 {tag['end']}")
    for rate in snapshot["tariffs"]:
        lines.append(f"已核资费：{rate['package']} / {rate['price_plan']}，{rate['amount']} / {rate['unit']}，"
                     f"周期 {rate['cycle']}，有效期 {rate['start']} 至 {rate['end']}，版本 {rate['version']}")
    return lines


def field_names(raw, field, name_path=None):
    """与实际单元格同形的业务名称。只有已写的关联和选项需要名称。"""
    kind = field["type"]
    if name_path is not None:
        if not unpack_array(raw):
            return []
        name = at(unpack_array(raw), name_path)
        require(receipt(name), "回读缺少节目包名称")
        return [name]
    names = []
    for item in unpack_array(raw):
        require(isinstance(item, dict), "回读缺少业务名称")
        key = "value" if kind in _SELECT else field.get("display_name_key", "name")
        require(receipt(item.get(key)), "回读缺少业务名称")
        names.append(item[key])
    return names


def approved_names(controls, config, values, web, plan_names, template):
    names = {}
    snapshot = config["order_snapshot"]
    for cell in controls:
        key, encoded = cell["controlId"], cell["value"]
        field = config["fields"][key]
        kind, draft = field["type"], field.get("draft")
        if kind not in _ARRAY:
            continue
        if draft == "packages":
            price = field["price_plan_control"]
            rows = []
            for package, row in zip(values[draft], subtable_rows(encoded), strict=True):
                children = {field[role]["control"]: [package[role + "_package"]] for role in ("current", "gift")}
                if field["children"][price]["type"] in _ARRAY:
                    children[price] = [plan_names[row[price]]]
                rows.append(children)
            names[key] = rows
        elif key == config["applicant_control"]:
            names[key] = [snapshot["member_names"][decode(encoded)[0]["accountId"]]]
        elif key == config["official"]["status_control"]:
            option_key, label = single_option(unpack_array(template[key]), "新建状态选项未确认")
            require(decode(encoded) == [option_key] and config["official"]["status_map"].get(label) == _NEW,
                    "新建状态显示名未确认")
            names[key] = [label]
        elif key in web and kind == 34:
            child, = field["children"]
            names[key] = [{child: [label]} for label in web[key][1]]
        elif key in web:
            names[key] = [web[key][1]]
        elif not decode(encoded):
            names[key] = []
        elif kind == 34:
            child, = field["children"]
            names[key] = [{child: [str(values[draft])]}]
        else:
            value = values[draft]
            names[key] = value if isinstance(value, list) else [str(value)]
    return names


def subtable_relation_list(actual, field):
    # 完整子表行含子控件，或以控件数组表示，仍按原路径逐项核对。
    return isinstance(actual, list) and (not actual or not all(
        isinstance(row, list) or (isinstance(row, dict) and field["children"].keys() & row.keys())
        for row in actual
    ))


def compare_approved(cell, actual, field, names, read_relations, tag_names, *, name_path=None):
    """确认写入键和值，并独立确认卡上对应的业务名称。"""
    key, expected = cell["controlId"], cell["value"]
    kind, draft = field["type"], field.get("draft")
    full_name_confirmed = None
    if draft == "user_tags" and kind == 29:
        try:
            full_name_confirmed = tag_names()
            if full_name_confirmed is False:
                return "不一致"
        except OutletConflict:
            raise
        except (Stop, KeyError, ValueError, TypeError, IndexError):
            pass
    if actual is _NO_CELL:
        return "缺失"
    if draft in ("company", "user_tags") and kind == 29:
        rows = read_relations(key)
        if isinstance(actual, list):
            require(relation_list_matches(actual, rows), "关联计数未确认")
            actual = len(actual)
        require(type(actual) is int and actual == len(rows), "关联计数未确认")
        ids = [item["sid"].lower() for item in decode(expected)]
        if sorted(ids) != sorted(row["rowId"].lower() for row in rows):
            return "不一致"
        if draft == "user_tags":
            return "一致" if full_name_confirmed else "无法核对"
        labels = [row.get(field["display_name_key"]) for row in rows]
        require(all(receipt(label) for label in labels), "公司名称未确认")
        return "一致" if names == labels else "不一致"
    if kind == 34 and subtable_relation_list(actual, field):
        rows = read_relations(key)
        require(relation_list_matches(actual, rows), "子表计数未确认")
        actual = rows
    if kind == 34 and type(actual) is int:
        rows = read_relations(key)
        require(actual == len(rows), "子表计数未确认")
        actual = rows
    if kind == 34:
        written_rows, observed_rows = subtable_rows(expected), subtable_rows(actual)
        if len(written_rows) != len(observed_rows):
            return "不一致"
        paths = {field[role]["control"]: field[role]["name_path"] for role in ("current", "gift")
                 if draft == "packages"}
        outcomes = []
        for row, observed, labels in zip(written_rows, observed_rows, names, strict=True):
            for child, spec in field["children"].items():
                try:
                    outcome = compare_approved({"controlId": child, "value": row[child]},
                                               observed.get(child, _NO_CELL), spec, labels.get(child),
                                               read_relations, tag_names, name_path=paths.get(child))
                except OutletConflict:
                    raise
                except (KeyError, TypeError, ValueError, ArithmeticError, Stop):
                    outcome = "无法核对"
                outcomes.append(outcome)
        return next((v for v in ("不一致", "缺失", "无法核对") if v in outcomes), "一致")
    if kind in _SELECT:
        options = unpack_array(actual)
        keys = [item["key"] if isinstance(item, dict) else item for item in options]
        require(all(receipt(key) for key in keys), "回读选项键未确认")
        observed = encode_cell(keys, field)
    else:
        observed = encode_cell(actual, field)
    if kind in (6, 8) and observed:
        require(Decimal(observed).is_finite(), "回读数字未确认")
    elif kind == 15 and observed:
        datetime.fromisoformat(observed)
    elif kind not in _ARRAY:
        require(actual is None or type(actual) in (str, int, float), "回读值格式未确认")
    if not equivalent(expected, observed, field):
        return "不一致"
    if kind in _ARRAY:
        labels = field_names(actual, field, name_path)
        expected_pairs = zip(map(compact, decode(expected)), names, strict=True)
        actual_pairs = zip(map(compact, decode(observed)), labels, strict=True)
        if sorted(expected_pairs) != sorted(actual_pairs):
            return "不一致"
    return "一致"


def compare_company(control, actual, field, read_relations, display_name):
    if field["type"] != 29:
        return "一致" if actual == control["value"] else "不确定"
    if isinstance(actual, list):
        selected = decode(control["value"])[0]["sid"]
        if not relation_list_matches(actual, [{"rowId": selected}]):
            return "不确定"
        actual = len(actual)
    if type(actual) is not int or actual != 1:
        return "不确定"
    try:
        rows = read_relations(control["controlId"])
        if len(rows) != 1:
            return "不确定"
        company_id = select_company_id(rows, field, display_name)
    except OutletConflict:
        raise
    except Stop:
        return "不确定"
    return "一致" if company_id.lower() == decode(control["value"])[0]["sid"].lower() else "不确定"


def compare_relation(control, count, field, read_relations, packages, tag_names):
    try:
        rows = read_relations(control["controlId"])
    except OutletConflict:
        raise
    except Stop:
        return "无法核对"
    if isinstance(count, list):
        if not relation_list_matches(count, rows):
            return "不一致"
        count = len(count)
    if type(count) is not int or count != len(rows):
        return "不一致"
    if field.get("draft") == "user_tags":
        matches = count == len(decode(control["value"])) and {row["rowId"].lower() for row in rows} == {
            item["sid"].lower() for item in decode(control["value"])
        }
        if tag_names is not None:
            try:
                matches = matches and tag_names()
            except OutletConflict:
                raise
            except Stop:
                return "无法核对"
    else:
        # 写入的节目包行按草稿顺序从模板挑选，关联对象在写入值中只保留 sid。
        try:
            expected = subtable_rows(control["value"])
            if any(not field["children"].keys() <= row.keys() for row in rows):
                return "缺失"
            matches = len(rows) == len(expected) and all(
                equivalent(written[key], encode_cell(row[key], child), child)
                for row, written in zip(rows, expected) for key, child in field["children"].items())
            if field.get("draft") == "packages":
                matches = matches and len(rows) == len(packages) and all(
                    relation_package_names(row, field) == draft_package_names(package)
                    for row, package in zip(rows, packages))
        except (Stop, KeyError, ValueError, TypeError):
            matches = False
    return "一致" if matches else "不一致"


def compare(expected, raw_cells, config, *, read_relations, packages, company=None, tag_names=None, approved=None):
    results, differences, inactive = [], [], []
    for control in expected:
        key = control["controlId"]
        field = config["fields"][key]
        actual = raw_cells.get(key, _NO_CELL)
        if approved is not None:
            try:
                result = compare_approved(control, actual, field, approved.get(key), read_relations, tag_names)
            except OutletConflict:
                raise
            except (Stop, KeyError, ValueError, TypeError, IndexError, ArithmeticError):
                result = "无法核对"
        elif field.get("draft") == "company":
            result = compare_company(control, actual, field, read_relations, company)
        elif (field.get("draft") == "user_tags" and "tag_search" in config["official"] and tag_names is None):
            result = "无法核对"
        elif field.get("draft") in ("user_tags", "packages") or (
                field["type"] == 34 and (type(actual) is int or subtable_relation_list(actual, field))):
            result = compare_relation(control, actual, field, read_relations, packages, tag_names)
        elif actual is _NO_CELL:
            result = "缺失"
        else:
            try:
                matches = equivalent(control["value"], encode_cell(actual, field), field)
            except (Stop, ValueError, TypeError, KeyError, IndexError):
                matches = False
            result = "一致" if matches else "不一致"
        conclusion = "一致" if result == "一致" else "写错" if result == "不一致" and approved is not None else "未确认"
        results.append({"字段名": field["label"], "结果": result, "结论": conclusion})
        if (config.get("order_snapshot", {}).get("web_rules") and result == "一致"
                and field["label"] in ("singlePurchaseTime", "升包执行任务状态值") and control["value"] == ""):
            inactive.append(field["label"])
        if result == "不一致":
            differences.append({"字段名": field["label"], "类型": field["type"]})
    counts = Counter(row["结果"] for row in results)
    snapshot = config.get("order_snapshot", {})
    classes = snapshot.get("template_sources", {})
    workflow = [row["字段名"] for cell, row in zip(expected, results)
                if classes.get(cell["controlId"], {}).get("source") == "工作流回填" and row["结果"] == "一致"]
    # 保留 X5 私有报告的历史字段。清理资格只取逐控件实比结果。
    legacy = [{"字段名": row["字段名"], "结果": "跳过" if cell["controlId"] in config["readback_skip"] else row["结果"]}
              for cell, row in zip(expected, results)]
    report = {"字段比对": legacy, "可能由工作流回填": differences, "逐项核对": results, "应核总数": len(expected),
              "差异字段": differences, "已核工作流字段": workflow, "已证不适用": inactive, "分类计数": dict(counts),
              "逐字段计数": [{"字段名": row["字段名"], "应核": 1, row["结果"]: 1} for row in results]}
    report["结论"] = ("写错" if any(row["结论"] == "写错" for row in results)
                    else "一致" if counts["一致"] == len(expected) else "未确认")
    return report, counts


class CreateResponse(http.client.HTTPResponse):
    """建单回执只接受完整的 HTTP 分块终止符。"""

    def _read_and_discard_trailer(self):
        remaining = _LIMIT
        while remaining > 0:
            line = self.fp.readline(remaining + 1)
            require(len(line) <= remaining and line.endswith(b"\r\n"), "建单分块响应不完整")
            if line == b"\r\n":
                return
            remaining -= len(line)
        raise Stop("建单分块响应不完整")

    def _get_chunk_left(self):
        if self.chunk_left == 0:
            require(self._safe_read(2) == b"\r\n", "建单分块响应不完整")
            self.chunk_left = None
        return super()._get_chunk_left()


def read_create_response(response):
    lengths = response.headers.get_all("Content-Length", [])
    encodings = response.headers.get_all("Transfer-Encoding", [])
    require(200 <= response.status < 300, "建单响应未确认")
    if encodings:
        require(len(encodings) == 1 and encodings[0].lower() == "chunked", "建单响应消息定界无效")
        require(response.chunked and not lengths, "建单响应消息定界无效")
        raw = response.read(_LIMIT + 1)
        require(len(raw) <= _LIMIT and response.isclosed(), "建单分块响应不完整")
        return raw
    require(len(lengths) == 1 and re.fullmatch(r"[0-9]+", lengths[0]), "建单响应长度未确认")
    expected = int(lengths[0])
    require(expected <= _LIMIT, "建单响应超出限制")
    raw = response.read(expected)
    require(len(raw) == expected, "建单响应长度未确认")
    return raw


class CreateRequest:
    """单跳、预建连，只有一个不可撤销的请求交付点。"""

    def __init__(self, spec, evidence, token, *, connect=http.client.HTTPSConnection, app_owner=None,
                 response_check=None):
        endpoint = spec["endpoint"]
        require(endpoint == {"host": _CREATE_HOST, "method": "POST", "path": _CREATE_PATH}
                and endpoint == evidence["create_endpoint"], "建单写入入口与授权登记不符")
        self.endpoint, self.spec, self._token = endpoint.copy(), spec, token
        self.connect = connect
        self.started = False
        # 正式单（#154）：建单请求体的 appId 与官方应用 ID 同值时，按该凭据的自有位置放行（字段级豁免）；不同值不豁免、照常检查。
        self.app_owner = app_owner
        # 060 flow：取记录 ID 前先核对回执外层（state、resultCode）；未传时行为不变。
        self.response_check = response_check

    def _app_fields(self, guard, body):
        """app_owner 登记时：凭据短于 8 字符即按凭据冲突停；顶层 appId 与该凭据逐字相等才豁免这一个字段，
        不相等则不给豁免（返回 None），照常按凭据检查整个请求体——含应用 ID 或令牌的 8 字符片段照停。"""
        if self.app_owner is None:
            return None
        app_id = guard.credentials.get(self.app_owner)
        if not (isinstance(app_id, str) and len(app_id) >= 8 and len(app_id.strip()) >= 8):
            guard.conflict = True
            raise OutletConflict()
        parsed = decode(body)
        if isinstance(parsed, dict) and type(parsed.get("appId")) is str and parsed["appId"] == app_id:
            return {"appId": self.app_owner}
        return None

    def check_body(self, body):
        """建单请求体的出口检查（规划与预建连共用）。豁免只给顶层 appId 一个字段，其余位置照常按凭据拦截。"""
        guard = _outlet.get()
        if guard is None:
            return
        fields = self._app_fields(guard, body)
        if fields is None:
            guard.check((body, decode(body)))
            return
        guard.check_body(body.decode("utf-8", "surrogateescape") if isinstance(body, bytes) else body, fields)

    def payload(self, controls):
        identifiers = self.spec["identifiers"]
        keys = ("worksheetId", "appId", "viewId", "projectId")
        require(set(identifiers) == set(keys) and all(receipt(identifiers[key]) for key in keys),
                "建单目标标识不全")
        return compact({**identifiers, "rowStatus": 1, "receiveControls": controls}).encode()

    @contextmanager
    def prepare(self, body):
        require(not self.started and len(body) <= _LIMIT, "建单请求已尝试或正文过长")
        check_outlet((self.endpoint, "Authorization", "md_pss_id ",
                      "Accept-Encoding", "identity", "Content-Type", "application/json; charset=utf-8",
                      "Content-Length", len(body)))
        self.check_body(body)
        guard = _outlet.get()
        if guard:
            guard.check(self._token, guard.session_owner)
        connection = self.connect(self.endpoint["host"], timeout=_CONNECT_TIMEOUT,
                                  context=ssl.create_default_context())
        connection.response_class = CreateResponse
        connection.set_debuglevel(0)
        try:
            connection.connect()
            connection.auto_open = 0
            request = httpx.Request("POST", "https://" + self.endpoint["host"] + self.endpoint["path"],
                                    content=body, headers={
                                        "Authorization": "md_pss_id " + self._token,
                                        "Accept-Encoding": "identity", "Content-Type": "application/json; charset=utf-8",
                                        "Content-Length": str(len(body)),
                                    })
            connection.putrequest(request.method, self.endpoint["path"], skip_host=True, skip_accept_encoding=True)
            for key, value in request.headers.raw:
                connection.putheader(key.decode("ascii"), value.decode("ascii"))

            def send(check_approval):
                require(not self.started and connection.sock is not None, "建单传输不可用")
                if guard:
                    guard.require_clear()
                    guard.check_http(request, headers={"authorization": (guard.session_owner, "md_pss_id ")},
                                     fields=self._app_fields(guard, request.content))
                check_approval()
                if guard:
                    guard.require_clear()
                    guard.started = True
                self.started = True
                connection.endheaders(body)

            def record_id():
                connection.sock.settimeout(_READ_TIMEOUT)
                response = connection.getresponse()
                raw = read_create_response(response)
                check_outlet(raw)
                parsed = decode(raw)
                if self.response_check is not None:
                    self.response_check(parsed)
                record_id = at(parsed, self.spec["response_id"])
                require(uuid_record(record_id), "建单记录编号未确认")
                return record_id

            yield send, record_id
        finally:
            connection.close()


def x5_projection(values, config, inactive):
    # 优惠扩展项仅核对既有模板复制控件。组装器继续使用原有草稿字段集。
    fields_config = {}
    names = set()
    for control, spec in config["fields"].items():
        name = spec.get("draft")
        if name is not None:
            require(name in _ORDER_FIELDS and name not in names, "草稿与模板字段映射不唯一")
            names.add(name)
        fields_config[control] = ({k: v for k, v in spec.items() if k != "draft"}
                                  if name in OFFER_FIELD_LABELS else spec)
    for name in sorted((values.keys() & OFFER_FIELD_LABELS.keys()) - names):
        raise Stop(f"当前 X5 无法核对优惠字段 {name}")
    projected = {k: v for k, v in values.items() if k in _DRAFT_FIELDS}
    for name in inactive.intersection(_VARIABLE):
        projected[name] = None
    return projected, {**config, "fields": fields_config}


def check_catalog(values, snapshot, results):
    if values.get("after_offer") != "指定节目包" and values.get("amount_mode") != "节目包资费":
        return
    catalog = TypeAdapter(BenefitCatalog).validate_json(compact(snapshot.get("benefit_catalog", {})), strict=True)
    if values.get("after_offer") == "指定节目包":
        require(catalog.package_names.count(values["after_offer_package"]) == 1, "优惠后目标节目包无法唯一核实")
    if values.get("amount_mode") == "节目包资费":
        requested = results["tariff"]["statement"]["value"]
        rate = catalog.rate(requested, date.fromisoformat(values["start_date"]))
        require(rate and values["tariff"] == {**requested, "version": rate.version}, "关联资费无唯一有效版本")
        require(values["recharge_amount"] == tariff_amount(rate.amount, values["tariff_multiplier"]),
                "充值金额与资费计算结果不一致")
        return rate


def check_write_credentials(encoded, spec, sensitive):
    reason = "建单字段与凭据冲突"
    require(not any(secret in encoded for secret in sensitive), reason, CredentialConflict)
    if spec["type"] == 34:
        for row in decode(encoded):
            for cell in row:
                check_write_credentials(cell["value"], spec["children"][cell["controlId"]], sensitive)
    elif spec["type"] in _ARRAY:
        for item in decode(encoded):
            values = item.values() if isinstance(item, dict) else (item,)
            require(not any(secret in value for value in values for secret in sensitive), reason, CredentialConflict)


def verify_order_request(payload, config, template, relations, values, inactive, sensitive, package_statement):
    schema = config["fields"]
    controls = {s["draft"]: c for c, s in schema.items() if "draft" in s}
    items = decode(payload)["receiveControls"]
    actual = {item["controlId"]: item["value"] for item in items}
    require(len(items) == len(actual) and actual.keys() == schema.keys()
            and all(item["type"] == schema[item["controlId"]]["type"] for item in items), "请求控件不完整")
    empty_fields = inactive | (OFFER_FIELD_LABELS.keys() - values.keys())
    labels = {**OFFER_FIELD_LABELS, "recharge_days": "充值天数", "gift_days": "赠送天数"}
    by_label = {label: name for name, label in labels.items()}
    for control, spec in schema.items():
        check_write_credentials(actual[control], spec, sensitive)
        for name in (spec.get("draft"), by_label.get(spec["label"], spec["label"])):
            if name in empty_fields:
                require(actual[control] == encode_cell(None, spec), f"请求中的优惠字段 {name} 须为空")
    option_fields = {"policy_type", "benefit_type", "maintain_mutual_exclusion_group",
                     "trigger_once", "repeat_bonus", "cancel_on_downgrade"}
    for name in values.keys() - {"user_tags", "packages", "company"}:
        control = controls.get(name)
        require(control is not None, f"草稿字段 {name} 无法核对模板")
        spec = schema[control]
        label = "优惠类型" if name == "benefit_type" else spec["label"]
        reason = f"字段 {label} 的写入值不一致"
        require(control not in config["fixed"] and control not in config["readback_skip"], reason)
        if type(values[name]) in (int, float):
            require(spec["type"] in (6, 8), reason)
        if name == "effective_multiplier":
            require(spec["type"] in (6, 8) and "draft_values" not in spec, reason)
        if name in option_fields or name in _CHOICES or spec["type"] in (9, 11):
            reason = f"字段 {spec['label']} 的选项标识、显示名或写入值不一致"
            require(spec["type"] in (9, 11), reason)
            key, label = single_option(unpack_array(template[control]), reason)
            mapping = spec.get("draft_values")
            require(label == values[name] and isinstance(mapping, dict)
                    and mapping.get(compact(label)) == [key]
                    and all(isinstance(keys, list) and all(receipt(k) for k in keys) and key not in keys
                            for other, keys in mapping.items() if other != compact(label))
                    and actual[control] == compact([key]), reason)
        elif spec["type"] not in _ARRAY:
            expected = encode_cell(values[name], spec)
            require(equivalent(actual[control], expected, spec)
                    and equivalent(draft_cell(values[name], spec), expected, spec), reason)
        else:
            require(actual[control] == verified_array_cell(template[control], values[name], spec), reason)
    snapshot = config.get("order_snapshot", {})
    require(receipt(snapshot.get("version")), "未登记查表快照版本")
    deadline = verify_selected_tags(config, controls, actual, relations, values, snapshot)
    names = verify_selected_packages(config, controls, actual, relations, values, snapshot, package_statement)
    return deadline, names


def verify_selected_tags(config, controls, actual, relations, values, snapshot):
    tags = decode(actual[controls["user_tags"]])
    rows = relations[controls["user_tags"]]
    keys = config["official"]["tag_relation"]["name_keys"]
    require([item["sid"] for item in tags] == select_tag_ids(rows, keys, values["user_tags"]), "请求标签不一致")
    dates = []
    for tag, item in zip(values["user_tags"], tags, strict=True):
        row, = [r for r in rows if r["rowId"] == item["sid"]]
        names = {normalize_template_name(n) for n in [tag, *(row.get(k) for k in keys)] if receipt(n)}
        by_name = [f for f in snapshot.get("tags", []) if normalize_template_name(f["name"]) in names]
        require(by_name and all(f["id"] == item["sid"] for f in by_name), "标签截止日或记录标识未确认")
        facts = [f for f in snapshot["tags"] if receipt(f.get("id")) and f["id"].lower() == item["sid"].lower()]
        ends = {calendar_date(f.get("end"), "标签截止日未确认") for f in facts}
        require(len(ends) == 1, "标签截止日登记冲突")
        require(all(type(f.get("shadow")) is bool for f in facts),
                "标签类型未确认")
        names.update(normalize_template_name(f["name"]) for f in facts)
        shadow = any(f["shadow"] for f in facts) or any(n.endswith("_image") for n in names)
        require(not shadow or len(tags) == 1, "影子标签须单选")
        dates.append(ends.pop())
    require(values["end_date"] <= max(dates).isoformat(), "政策结束日期晚于标签截止日")
    require(values["user_tags"] == [values["policy_name"]], "定向政策名称须与唯一标签一致")
    return max(dates)


def verify_selected_packages(config, controls, actual, relations, values, snapshot, statement):
    schema = config["fields"]
    reason = "节目包缺少唯一有效的销售品或请求记录不一致"
    day = date.fromisoformat(values["start_date"])
    companies = [r for r in snapshot.get("companies", []) if r["name"] == values["company"]
                 and r["country"] == config["template"]["country"]["value"]]
    require(len(companies) == 1 and receipt(companies[0]["id"]), "公司主体未确认")
    company_control = controls["company"]
    company_spec = schema[company_control]
    if company_spec["type"] == 29:
        company_id = select_company_id(relations[company_control], company_spec, values["company"])
        require(actual[company_control] == encode_cell([company_id], company_spec), "请求公司与已核主体不一致")
    else:
        require(actual[company_control] == encode_cell(values["company"], company_spec), "请求公司与已核主体不一致")
    levels = decode_package_levels(snapshot.get("package_levels", "").encode())
    offers = levels.for_company(values["company"], companies[0]["id"])
    package_control = controls["packages"]
    spec = schema[package_control]
    request_rows = decode(actual[package_control])
    require(len(request_rows) == len(values["packages"]), reason)
    proof = "节目包缺少原文归属依据"
    declared = statement["value"]
    require(isinstance(declared, list) and len(declared) == len(request_rows), proof)
    required_names = set()
    current_ids = set()
    for cells, package, original in zip(request_rows, values["packages"], declared, strict=True):
        require(isinstance(original, dict) and original.keys() == package.keys(), proof)
        name = original["current_package"]
        require(name == package["current_package"], reason)
        current = unique_offer(offers, name, "基本", day)
        gift_name = package["gift_package"]
        require(current and receipt(gift_name) and gift_name.endswith("_copy"), reason)
        required_names.add(name)
        base_name = original["gift_package"]
        if values["benefit_type"] == "赠送时长":
            require(base_name in (None, name, name + "_copy"), reason)
            base = current
        else:
            require(receipt(base_name), proof)
            required_names.add(base_name)
            base = unique_offer(offers, base_name, "基本", day)
        require(current.id.lower() not in current_ids, "节目包当前销售品重复")
        current_ids.add(current.id.lower())
        gift = copy_for(offers, base, day) if base else None
        require(gift and gift.name == gift_name, reason)
        children = {cell["controlId"]: cell["value"] for cell in cells}
        for role, offer in (("current", current), ("gift", gift)):
            child = spec[role]["control"]
            entries = unpack_array(children[child])
            require(len(entries) == 1 and relation_item(entries[0], "sid",
                    spec["children"][child].get("relation_id_key", "rowid"))["sid"] == offer.id, reason)
    require(all(name == name.strip() for name in required_names), proof)
    catalog = TypeAdapter(BenefitCatalog).validate_json(compact(snapshot.get("benefit_catalog", {})), strict=True)
    catalog_names = {offer.name for offer in levels.offers} | set(catalog.package_names)
    catalog_names.update(rate.base_package for rate in catalog.tariffs)
    return required_names, catalog_names


def package_mentions(text, start, end, catalog):
    """原文中的完整目录名须全部落在同一引文内。较长或交叠的解释排除短名。"""
    spans = []
    for name in catalog:
        require(receipt(name), "节目包目录名称无效")
        index = text.find(name, max(0, start - len(name)))
        while 0 <= index < end:
            spans.append((index, index + len(name), name))
            index = text.find(name, index + 1)
    return {name for left, right, name in spans if start <= left and right <= end
            and not (left and text[left-1].isascii() and text[left-1].isalnum() and name[0].isascii())
            and not (right < len(text) and text[right].isascii() and text[right].isalnum() and name[-1].isascii())
            and not any(a < right and left < b and (a < left or b > right) for a, b, _ in spans)}


def credential_fragments(values, width=4):
    return {value[i:i + width] for value in values for i in range(len(value) - width + 1)}


def registered_windows(text, fragments):
    return ((i, i + 4) for i in range(len(text) - 3) if text[i:i + 4] in fragments)


def order_summary(values, config, adjustments, excerpts, sources, secrets, deadline, package_names, request_lines=()):
    pattern = re.compile("|".join(map(re.escape, sorted(secrets, key=len, reverse=True))))
    fragments = credential_fragments(secrets)
    # 同一来源可拆为多个连续或重叠块。拼回连续区间再判引文与凭据的交集。
    redactions = {}
    for origin in {block.source_id for block in sources.blocks.values()}:
        segments = []
        for block in sorted((b for b in sources.blocks.values() if b.source_id == origin), key=lambda b: b.start):
            if segments and block.start <= segments[-1][0] + len(segments[-1][1]):
                start, text, ids = segments[-1]
                segments[-1] = start, text + block.text[max(0, start + len(text) - block.start):], [*ids, block]
            else:
                segments.append((block.start, block.text, [block]))
        for start, text, blocks in segments:
            redact = _CardRedaction(text, pattern, fragments, source_spans=registered_windows(text, fragments))
            for block in blocks:
                redactions[block.id] = (redact, block.start - start)
    def checked_display_value(text):
        for redact, _ in redactions.values():
            displayed, = redact.free_texts([text])
            require(displayed == text, "建单字段与凭据冲突", CredentialConflict)
        return text

    labels = {s["draft"]: s["label"] for s in config["fields"].values() if "draft" in s}
    # 原文坐标保护短摘录；引文拼接坐标补上跨条目出现的登记片段。
    joined = "".join(text for _, _, text, _ in excerpts)
    spans = list(registered_windows(joined, fragments))
    offset = 0
    for _, span, text, _ in excerpts:
        redact, block_offset = redactions[span.source_id]
        spans.extend((offset + left, offset + right)
                     for left, right in redact._overlaps(block_offset + span.start, len(text)))
        offset += len(text)
    grouped = _CardRedaction(joined, pattern, fragments, source_spans=spans)
    offset = 0
    evidence_lines = []
    required_names, catalog = package_names
    original_names, visible_names = set(), set()
    for name, span, text, declared in excerpts:
        shown = grouped.display(text, offset)
        require(not any(secret in shown for secret in secrets), "展示字段与凭据冲突", CredentialConflict)
        evidence_lines.append(f"{labels.get(name, name)}依据：" + shown)
        if name == "packages" and declared:
            redact, block_offset = redactions[span.source_id]
            names = package_mentions(redact.body, block_offset + span.start, block_offset + span.end, catalog)
            original_names.update(names)
            if "[已脱敏]" not in shown:
                visible_names.update(names)
        offset += len(text)
    require(required_names <= original_names, "节目包缺少原文归属依据")
    require(required_names <= visible_names,
            "节目包原文归属依据已脱敏", CredentialConflict)
    for name in ("policy_name", "user_scope"):
        checked_display_value(values[name])
    for tag in values["user_tags"]:
        checked_display_value(tag)
    for row in values["packages"]:
        for value in row.values():
            if value:
                checked_display_value(value)
    lines = [card_summary(values), *(f"{labels.get(k, k)}：{checked_display_value(str(v))}" for k, v in values.items()
             if k not in (*_VARIABLE, "user_tags", "packages")), f"用户范围：{values['user_scope']}",
             f"标签最晚截止日：{deadline}", *("自动调整：" + a for a in adjustments)]
    summary = "\n".join([*lines, *(checked_display_value(line) for line in request_lines), *evidence_lines])
    require(not any(secret in summary for secret in secrets), "展示字段与凭据冲突", CredentialConflict)
    return summary


def card_summary(values, *, default_mutual_exclusion=False):
    tags = "、".join(values["user_tags"]) or "无"
    packages = "；".join(f"{row['current_package']} / {row['gift_package'] or '无赠送包'}"
                        for row in values["packages"])
    adjustment = "自动调整：互斥组按默认填是\n" if default_mutual_exclusion else ""
    return (f"拟建 X5 测试单 1 条\n政策名称：{values['policy_name']}\n"
            f"起止日期：{values['start_date']} 至 {values['end_date']}\n"
            f"充值 / 赠送天数：{values.get('recharge_days', '不适用')} / {values.get('gift_days', '不适用')}\n"
            f"用户标签：{tags}\n节目包（当前 / 赠送）：{packages}\n"
            f"{adjustment}同意后将建单并触发同国家政策重算。请在测试与清理期间保持该记录状态。")


def stop_if_interrupted(stop):
    guard = _outlet.get()
    if guard:
        guard.require_clear()
    if stop.is_set():
        raise Stop("审批监听已停止或执行中断")


def abandon(ledger, feishu, approval_id, binding, announce, reason):
    if approval_id is not None:
        feishu.close_create_approval(approval_id, binding)
    ledger.append("aborted_before_write", allowed_writes=0)
    ledger.append("approval_closed", reason=reason)
    announce(f"未建单（{reason}）")


def delete_test(api, ledger, record_id, recipients, evidence, announce, stop, readback, *, pause, monotonic):
    def checked_record(raw):
        require(raw is not _MISSING, "删除前记录不存在")
        result = api.record(api.detail(raw, record_id))
        require(result.name == ledger.name, "删除前名称或记录编号回读不符")
        require(result.status == _NEW, "删除前状态须为新建")
        # 详情已核对身份，后续请求沿用台账中的大小写。
        return replace(result, record_id=record_id)

    try:
        ledger.registered(record_id)
        require_notices(recipients, evidence)
        announce("开始核验 D15 删除条件")
        deadline = monotonic() + _STABILITY_TIMEOUT
        earlier = checked_record(readback)
        unstable = "政策状态或更新时间未在 120 秒内稳定"
        while True:
            require(monotonic() + _STABILITY_INTERVAL <= deadline, unstable)
            stop_if_interrupted(stop)
            pause(_STABILITY_INTERVAL)
            stop_if_interrupted(stop)
            budget = deadline - monotonic()
            require(budget > 0, unstable)
            raw = api.read(record_id, budget=budget)
            require(monotonic() <= deadline, unstable)
            observed = checked_record(raw)
            if observed == earlier:
                break
            earlier = observed
        api.history(earlier)
        ledger.append("delete_attempt", record_id)
        latest = checked_record(api.read(record_id))
        require(latest == earlier, "状态历史与最新回读不一致")
        stop_if_interrupted(stop)
        api.delete(latest)
        missing = api.read(record_id) is _MISSING
        same_name = api.find(ledger.name)
        require(missing, "删除后未收到登记的记录不存在信号")
        require(not same_name, "删除后仍有同名记录")
        stop_if_interrupted(stop)
    except (Exception, KeyboardInterrupt) as error:
        ledger.append("delete_unconfirmed", record_id)
        if isinstance(error, OutletConflict):
            raise
        reason = str(error) if type(error) is Stop else "删除状态未确认"
        announce(f"删除未获确认（{reason}），需人工核对")
        if isinstance(error, KeyboardInterrupt):
            raise
        raise Stop(reason) from None
    ledger.append("delete_verified", record_id)
    announce("删除已核验，官方接口回读记录不存在且未查到同名记录")


@dataclass(frozen=True)
class ReadbackResult:
    conclusion: str
    cleanup_verified: bool = False

    def __bool__(self):
        return self.conclusion == "一致" and self.cleanup_verified


def reconcile_unknown(ledger, api, *, prior_conflict=False):
    api.reconciling = True
    try:
        matches = api.find(ledger.name)
        ledger.append("create_reconciled_read", matches[0] if len(matches) == 1 else None,
                      candidates=len(matches))
    except OutletConflict:
        ledger.append("readback_unconfirmed")
        raise
    except (Exception, KeyboardInterrupt):
        ledger.append("readback_unconfirmed" if prior_conflict
                      else "create_reconciled_read_unconfirmed")
    finally:
        api.reconciling = False


def run_order(ledger, api, create, feishu, window, payload, summary, controls, config, evidence,
              contact, login_check, stop, *, packages, company,
              clock=time.time, pause=time.sleep, monotonic=time.monotonic, check_start_date=None,
              source_version=None, current_version=None, tag_names=None, approved=None):
    def announce(text, *, readback=False):
        prefix = "" if readback else f"{ledger.name} · "
        message = f"{prefix}{text}\n{contact}"
        check_outlet(message)
        feishu.transport.announce(message)

    registration_hash = digest(ledger.registration.encode())

    def approval_binding(version):
        return "create:" + digest(compact([registration_hash, digest(payload), summary, version]).encode())

    binding = approval_binding(source_version)

    def check_sources():
        if current_version is not None:
            require(binding == approval_binding(current_version()), "建单来源或放行登记已变化，需重新审批")

    approval_id = None

    def prepare():
        stop_if_interrupted(stop)
        require(not api.find(ledger.name), "已存在同名记录，需人工")
        check_sources()

    def record_attempt():
        stop_if_interrupted(stop)
        ledger.append("create_attempt")

    def final_approval(check_approval):
        login_check()
        check_sources()
        stop_if_interrupted(stop)
        if check_start_date is not None:
            check_start_date()
        check_approval()

    try:
        while not feishu.approval_connection_ready():
            stop_if_interrupted(stop)
            require(window.contains(clock()), "审批到期")
            pause(0.05)
        check_outlet((binding, summary))
        approval_id = feishu.publish_approval(binding, summary)
        ledger.append("card_published")
        while (status := feishu.approval_status(approval_id, binding)) == "pending":
            stop_if_interrupted(stop)
            require(window.contains(clock()), "审批到期")
            pause(0.05)
        if status != "approve":
            raise Stop("群卡片已驳回" if status == "reject" else "审批到期或断线")
        with create.prepare(payload) as (transmit, read_id):
            def check_before_transport(check_approval):
                transmit(lambda: final_approval(check_approval))

            require(feishu.send_first_create(approval_id, binding, prepare, record_attempt, check_before_transport),
                    "建单审批已关闭")
            record_id = read_id()
        ledger.append("created", record_id)
    except (Exception, KeyboardInterrupt) as error:
        interrupted = isinstance(error, KeyboardInterrupt)
        if create.started:
            ledger.append("create_unknown")
            reconcile_unknown(ledger, api, prior_conflict=isinstance(error, OutletConflict))
            if isinstance(error, OutletConflict):
                raise
            announce(_UNKNOWN_NOTICE)
            raise Stop(_UNKNOWN_STOP) from None
        if isinstance(error, OutletConflict):
            if approval_id is not None:
                feishu.close_create_approval(approval_id, binding)
            ledger.append("aborted_before_write", allowed_writes=0)
            raise
        reason = str(error) if type(error) in (Stop, ApprovalClosed) else "审批或建单准备未完成"
        if interrupted:
            reason = "执行中断"
        abandon(ledger, feishu, approval_id, binding, announce, reason)
        return False

    path = ledger.directory / f"create-readback-{registration_hash}.json"
    expected = decode(payload)["receiveControls"]
    report = {}
    persisted = False
    try:
        try:
            stop_if_interrupted(stop)
            raw = api.read(record_id)
            observed = api.detail(raw, record_id)
        except OutletConflict:
            raise
        except (KeyError, TypeError, ValueError, Stop):
            report = {"字段比对": [{"字段名": config["fields"][cell["controlId"]]["label"], "结果": "无法核对", "结论": "未确认"}
                                  for cell in expected], "应核总数": len(expected),
                      "分类计数": {"无法核对": len(expected)}}
            report.update(结论="未确认", 逐项核对=report["字段比对"])
            exclusive(path, report)
            persisted = True
            raise
        report, counts = compare(expected, observed, config, read_relations=lambda key: api.relations(record_id, key),
                                 packages=packages, company=company, tag_names=tag_names, approved=approved)
        exclusive(path, report)
        persisted = True
        ledger.append("readback_compared", record_id, counts=dict(counts), total=len(expected), 结论=report["结论"],
                      逐项核对=report["逐项核对"] if approved is not None else [])
    except (Exception, KeyboardInterrupt) as error:
        ledger.append("readback_unconfirmed", record_id, 结论=report.get("结论", "未确认"),
                      逐项核对=report.get("逐项核对", []))
        if isinstance(error, OutletConflict):
            raise
        if approved is None:
            announce("官方回读未获确认，已停止，需人工核对", readback=True)
        if isinstance(error, KeyboardInterrupt):
            raise
        if approved is not None and persisted:
            return ReadbackResult(report.get("结论", "未确认"), cleanup_verified=False)
        raise Stop("官方回读未获确认") from None
    if approved is not None and counts["一致"] != len(expected):
        return ReadbackResult(report["结论"])
    if approved is None:
        legacy = Counter(row["结果"] for row in report["字段比对"])
        announce(f"官方回读 应核 {len(expected)} / 已确认 {counts['一致']} / 不确定 {counts['不确定']} / "
                 f"不一致 {counts['不一致']} / 缺失 {counts['缺失']} / 无法核对 {counts['无法核对']}；"
                 f"原报告 一致 {legacy['一致']} / 不一致 {legacy['不一致']} / 缺失 {legacy['缺失']} / "
                 f"跳过 {legacy['跳过']} / 无法核对 {legacy['无法核对']}", readback=True)
    if counts["一致"] != len(expected):
        announce("公司回读不确定，已保留记录，需人工核对" if counts["不确定"] else "回读未确认，已保留记录，需人工核对",
                 readback=True)
        if api.record(observed).status != _NEW:
            ledger.append("delete_unconfirmed", record_id)
            raise Stop("删除前状态须为新建")
        return False
    try:
        delete_test(api, ledger, record_id, notice_recipients(config), evidence, announce, stop, raw,
                    pause=pause, monotonic=monotonic)
    except OutletConflict:
        raise
    except Exception:
        if approved is None:
            raise
        return ReadbackResult(report["结论"], cleanup_verified=False)
    return ReadbackResult("一致", cleanup_verified=True) if approved is not None else True


class Arguments(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "参数无效，请查看 --help。\n")


def run(args, directory, *, clock=time.time):
    guard = _outlet.get()
    if guard is None:
        with outlet_scope() as guard:
            return _run(args, directory, clock, guard)
    return _run(args, directory, clock, guard)


# 只记录固定配置键名；扩展键和动态标识使用对应的入口参数名。
_CONFIG_SECTIONS = frozenset({
    "applicant_control", "configurator", "create", "fields", "fixed", "notice_recipients",
    "official", "order_snapshot", "readback_skip", "template",
})


def check_configuration(guard, secrets, config):
    for settings, known_keys, source in (
        (secrets, CONFIG_KEYS, "--env-file"), (config, _CONFIG_SECTIONS, "--config"),
    ):
        for key, value in settings.items():
            try:
                guard.check(key)
                guard.check(value, key if settings is secrets else None)
            except OutletConflict:
                # 键名本身也可能命中凭据；这种情况只写固定入口名。
                label = key if key in known_keys else source
                try:
                    guard.check(label)
                except OutletConflict:
                    label = "配置"
                logging.getLogger("qianshu").error("%s 键=%s", _LOCAL_CONFLICT, label)
                raise


def load_settings(values):
    return Settings(values["FEISHU_APP_ID"], values["FEISHU_APP_SECRET"], values["FEISHU_CHAT_ID"],
                    values["FEISHU_BOT_OPEN_ID"].strip(),
                    frozenset(item.strip() for item in values["FEISHU_ALLOWED_SENDER_IDS"].split(",") if item.strip()),
                    (values.get("FEISHU_APPROVED_FINGERPRINT") or "").strip().lower(),
                    tenant_key=values.get("FEISHU_TENANT_KEY", "").strip() or None,
                    callback_max_age=float(values.get("FEISHU_CALLBACK_MAX_AGE_SECONDS", "30")))


def path_present(path, reason):
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        raise Stop(reason) from None
    return True


def trial_marker_present(directory):
    root = Path(__file__).resolve().parents[3]
    return any(path_present(path / "trial-config.json", "050 配置已禁用原格式 X5 入口")
               for path in (root / ".private", directory))


def _run(args, directory, clock, guard):
    disabled = "050 配置已禁用原格式 X5 入口"
    require(not trial_marker_present(directory), disabled)
    require_private_directory(directory, "运行目录下 .private 须为 0700 的私有目录")
    try:
        config_data = private_bytes(args.config)
        config = decode(config_data)
        snapshot_keys = {"web_rules", "verified_combinations", "concurrent_policies", "condition_scenario",
                         "tariffs", "upgrade_tasks", "upgrade_task_id", "template_sources", "member_names", "plan_ids"}
        require(not (snapshot_keys.intersection(config.get("order_snapshot", {}))
                     or {"tariffs", "tasks", "tag_search", "products", "plans", "company_rows"}.intersection(config["official"]) or "trial" in config
                     or any(field.get("label") in WEB_TYPES for field in config["fields"].values())), disabled)
        authorizations = decode(private_bytes(directory / "create-authorizations.json"))
        require(not any({"tag_scope", "web_rules_sha256", "concurrent_scope", "tariffs_scope", "tasks_scope", "products_scope", "plans_scope", "company_rows_scope"}.intersection(entry)
                        for entry in authorizations.values()), disabled)
        require(isinstance(config["official"], dict) and isinstance(config.get("order_snapshot", {}), dict)
                and isinstance(authorizations, dict) and all(isinstance(v, dict) for v in authorizations.values()), disabled)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, Stop):
        raise Stop(disabled) from None
    return _run_registered(args, directory, clock, guard, config_data, authorizations)


def order_profiles(config, evidence):
    """(050 网页字段路径, 标签全表核验路径)。X5 与 #154 正式单共用同一判据。"""
    web = ("web_rules" in config.get("order_snapshot", {}) or "web_rules_sha256" in evidence
           or any(spec["label"] in WEB_TYPES for spec in config["fields"].values()))
    return web, web or "tag_search" in config["official"] or "tag_scope" in evidence


def selected_template_tags(config, controls, relations, values, snapshot):
    """请求所选标签须在模板关联与快照中按全名唯一对应；返回所选标签。"""
    key = next(key for key, field in config["fields"].items() if field.get("draft") == "user_tags")
    selected = next(decode(cell["value"]) for cell in controls if cell["controlId"] == key)
    keys = config["official"]["tag_relation"]["name_keys"]
    for name, item in zip(values["user_tags"], selected, strict=True):
        require(any(row["rowId"] == item["sid"] and any(row.get(k) == name for k in keys)
                    for row in relations[key]) and any(row["name"] == name and row["id"] == item["sid"]
                    for row in snapshot["tags"]), "模板或快照标签全名未确认")
    return selected


def readback_tag_names_check(api, scope, names, selected):
    """写后独立核对所选标签的当前全名与全表唯一性；已证实的异名返回假，无法确认时停止。"""
    try:
        targeted = api.selected_tag_names(scope, selected)
    except OutletConflict:
        raise
    except (Stop, KeyError, ValueError, TypeError):
        targeted = None
    if targeted is not None and targeted != names:
        return False
    index = api.tag_index(scope)
    for name, item in zip(names, selected, strict=True):
        row_id = item["sid"].lower()
        if any(other != name and row_id in ids for other, ids in index.items()):
            return False
    require(targeted is not None and all(index.get(name) == [item["sid"].lower()]
            for name, item in zip(names, selected, strict=True)), "标签全名唯一性未确认")
    return True


def check_search_binding(config, official):
    worksheet = config["create"]["identifiers"]["worksheetId"]
    require(receipt(worksheet) and official["search"]["path"] == f"/v3/app/worksheets/{worksheet}/rows/list",
            "官方读写与建单目标表不一致")
    require(config["fields"].get(official["search"]["name_control"], {}).get("draft") == "policy_name",
            "同名查询字段与建单政策名称不一致")


@contextmanager
def official_reader(official, token, app_id, *, check=None):
    timeout = httpx.Timeout(_READ_TIMEOUT, connect=_CONNECT_TIMEOUT)
    with httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        api = Official(official, token, app_id, client)
        def check_request(request):
            api.check_wire_request(request)
            if check is not None:
                check(api, request)
        CheckedHTTPTransport(client, check_request)
        yield api


def resume_unknown(ledger, rows, guard, config, config_data, authorizations, official_token, official_app_id):
    state = creation_state(rows)
    require(state in {"attempt", "unknown", "conflict"}, "登记编号已使用")
    guard.unknown_reentry = True
    ledger.name = rows[0].get("name")
    try:
        require(state != "conflict", _UNKNOWN_STOP)
        guard.check((ledger.registration, ledger.name))
        sensitive = {form for value in guard.credentials.values() for form in (value, value.strip())}
        require(re.fullmatch(r"[A-Za-z0-9_-]{1,200}", ledger.registration)
                and not any(secret in ledger.registration or ledger.registration in secret
                            or secret in ledger.name for secret in sensitive)
                and not any(registered_windows(ledger.name, credential_fragments(sensitive))),
                _UNKNOWN_STOP, CredentialConflict)
        if state == "attempt":
            ledger.append("create_unknown")
        evidence = authorizations.get(ledger.registration, {})
        require(evidence.get("is_test") is True and evidence.get("config_sha256") == digest(config_data),
                _UNKNOWN_STOP)
        official = config["official"]
        check_search_binding(config, official)
        with official_reader(official, official_token, official_app_id) as api:
            reconcile_unknown(ledger, api)
    except CredentialConflict:
        raise
    except (Exception, KeyboardInterrupt):
        # 绑定或本地落盘失败时保留原资格，无论如何都须交人工。
        pass
    announce_unknown(guard)
    raise Stop(_UNKNOWN_STOP)


def read_x5_settings(env_file, *, filter_stream=None):
    if filter_stream is not None:
        with env_file.open("rb", buffering=0) as stream:
            return dotenv_values(stream=filter_stream(stream), interpolate=False)
    with env_file.open(encoding="utf-8-sig") as stream:
        return dotenv_values(stream=stream, interpolate=False)


def configure_x5_outlet(guard, secrets, config, login):
    official = config["official"]

    def official_setting(key):
        name = official[key]
        require(isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name),
                "官方接口环境配置键无效")
        value = secrets.get(name)
        require(secret_safe(value), "官方接口鉴权配置无效")
        return value

    display_settings = LOGGABLE_CONFIG_KEYS | {"FEISHU_CALLBACK_MAX_AGE_SECONDS"}
    official_keys = {official["token_key"], official["app_id_key"]}
    credentials = {key: value for key, value in secrets.items()
                   if receipt(value) and (key not in display_settings or key in official_keys)}
    for index, cookie in enumerate(login["cookies"]):
        if receipt(cookie.get("value")):
            credentials[("cookie", index)] = cookie["value"]
    guard.configure(credentials)
    check_configuration(guard, secrets, config)
    return credentials, official_setting


def _run_registered(args, directory, clock, guard, config_data, authorizations):
    config = decode(config_data)
    login_path = directory / "mingdao-state.json"
    login_data = private_bytes(login_path)
    login = decode(login_data)
    def read_settings():
        return read_x5_settings(args.env_file)

    secrets = read_settings()
    official = config["official"]
    credentials, official_setting = configure_x5_outlet(guard, secrets, config, login)
    guard.check((_LOCAL_CONFLICT, "create_reserved", "create_attempt", "created", "create_unknown", "aborted_before_write",
                 "approval_closed", "card_published", "create_reconciled_read", "create_reconciled_read_unconfirmed",
                 "readback_unconfirmed", "readback_compared", "delete_attempt", "delete_unconfirmed", "delete_verified",
                 "registration", "record_id", "allowed_writes", "candidates"))
    guard.settings = load_settings(secrets)
    token = extract_token(login, config["create"]["session_cookie"])
    guard.session_owner = next(key for key in credentials if isinstance(key, tuple) and credentials[key] == token)
    official_token = official_setting("token_key")
    official_app_id = official_setting("app_id_key")
    sensitive = {form for value in credentials.values() for form in (value, value.strip())}
    configurator = config["configurator"]
    guard.configuration_checked = True
    if path_present(directory / "trial-orders.jsonl", "建单台账无法核实"):
        with ledger_open(directory, args.registration, None) as ledger:
            rows = [row for row in ledger.records() if row["registration"] == args.registration]
            if rows:
                resume_unknown(ledger, rows, guard, config, config_data, authorizations, official_token, official_app_id)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", args.registration):
        # 新号仍须确认整个 Trace 可用，才能按建单前凭据冲突处理。
        with ledger_open(directory, args.registration, None) as ledger:
            ledger.check_available()
            raise CredentialConflict("展示字段与凭据冲突")

    draft_data = private_bytes(args.draft)
    evidence = authorizations[args.registration]
    recipients = notice_recipients(config)
    notices = notice_summary(recipients, evidence.get("notices"))
    registration_hash = digest(args.registration.encode())

    def write_preflight_failure(error):
        exclusive(directory / f"create-preflight-{registration_hash}-{time.time_ns()}.json",
                  {"结果": "未建单", "原因": str(error), "通知回执": notices})

    try:
        window = preflight(evidence, recipients, config_data, draft_data, login_data, clock)
        draft, sources, owners = order_material(decode(draft_data), evidence.get("policy_id"))
        options_path = Path(__file__).resolve().parents[3] / "rules" / "parse-options.tsv"
        options_data = options_path.read_bytes()
        values, inactive, adjustments, excerpts, pending = order_fields(
            draft, sources, owners, datetime.fromtimestamp(clock(), UTC).date(), options_data)
        require(values["policy_name"].startswith(_PREFIX), "X5 草稿名称缺少测试前缀")
        snapshot = config.get("order_snapshot", {})
        verify_company_inputs(draft, sources, owners, snapshot, config["template"]["country"]["value"])
        catalog_rate = check_catalog(values, snapshot, draft["field_results"])
        projected, assembly_config = x5_projection(values, config, inactive)
    except OutletConflict:
        raise
    except Stop as error:
        write_preflight_failure(error)
        raise
    except (KeyError, ValueError, TypeError, AttributeError):
        error = Stop("草稿字段或来源证据无效")
        write_preflight_failure(error)
        raise error from None

    def login_check():
        require(not pending, "降包用户取消优惠须确认具体取值")
        current = private_bytes(login_path)
        require(digest(current) == evidence["login_sha256"]
                and extract_token(decode(current), config["create"]["session_cookie"]) == token,
                "建单登录状态已变化")

    def check_proof_window():
        if tag_profile:
            require(clock() < utc(evidence["tag_scope"]["unique_until"]).timestamp(), "标签唯一性证明已到期")
        if web_profile:
            require(clock() < utc(snapshot["concurrent_policies"]["valid_until"]).timestamp(), "同期政策来源已过期")

    def check_start_date():
        today = datetime.fromtimestamp(clock(), UTC).date()
        approved_start = effective_start_date(date.fromisoformat(draft["start_date"]["value"]), today)
        require(values["start_date"] == approved_start.isoformat(),
                "经卡片确认的开始日期已过，需重新审批")
        check_proof_window()

    create = CreateRequest(config["create"], evidence, token)
    check_search_binding(config, official)
    with ledger_open(directory, args.registration, values["policy_name"]) as ledger:
        ledger.check_available()
        reason = "展示字段与凭据冲突"
        contact_id = configurator.get("id")
        require(isinstance(contact_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", contact_id),
                reason, CredentialConflict)
        identifiers = (args.registration, contact_id)
        require(not any(secret in identifier or identifier in secret
                        for identifier in identifiers for secret in sensitive)
                and credential_fragments(identifiers, 8).isdisjoint(credential_fragments(sensitive, 8)),
                reason, CredentialConflict)
        label = configurator["label"]
        contact = mention(contact_id, label)
        displayed = [values["policy_name"], label, escape(label),
                     *(spec["label"] for spec in config["fields"].values())]
        fragments = credential_fragments(sensitive)
        require(not any(secret in contact for secret in sensitive)
                and not any(secret in item for item in displayed for secret in sensitive)
                and not any(any(registered_windows(item, fragments)) for item in displayed),
                reason, CredentialConflict)
        summary = card_summary(values)
        require(not any(secret in summary for secret in (token, official_token, official_app_id)),
                "展示字段与凭据冲突", CredentialConflict)
        with official_reader(official, official_token, official_app_id) as api:
            template_id = config["template"]["row_id"]
            require(uuid_record(template_id), "模板记录编号须为 UUID")
            cells = api.detail(api.read(template_id), template_id)
            relations = {}
            def template_rows(control):
                relations[control] = api.relations(template_id, control)
                return relations[control]

            web_profile, tag_profile = order_profiles(config, evidence)
            plan_names = {}
            def web_fields(company_row, _packages):
                return project_web_fields(config, evidence, values, company_row, request_cells, clock)

            try:
                platform_sources = {}
                request_cells = cells
                request_relations = relations
                if web_profile:
                    for control, field in config["fields"].items():
                        if field.get("draft") in ("company", "user_tags", "packages"):
                            template_relation_rows(cells, control, template_rows, field["label"])
                    verified = verified_order_rows(api, config, evidence, values, cells, relations, catalog_rate, clock)
                    config, values = verified.config, verified.values
                    request_cells, request_relations = verified.cells, verified.relations
                    plan_names, platform_sources = verified.plan_names, verified.sources
                    projected, assembly_config = x5_projection(values, config, inactive)
                controls, fields_summary, web = assemble_controls(
                    projected, request_cells, assembly_config,
                    request_relations.__getitem__ if web_profile else template_rows,
                    is_test=evidence["is_test"], web_fields=web_fields if web_profile else None,
                    array_controls={c for c, s in config["fields"].items()
                                    if s.get("draft") in values and "draft" not in assembly_config["fields"][c]
                                    and s["type"] in (10, 26, 29, 34)},
                )

                if tag_profile:
                    selected_tags = selected_template_tags(config, controls, relations, values, snapshot)
                    def tag_version():
                        return api.verified_tag_version(evidence.get("tag_scope"), values["user_tags"], selected_tags, clock)

                    initial_tag_version = platform_sources["tags"][0] if web_profile else tag_version()
                payload = create.payload(controls)
                deadline, package_names = verify_order_request(
                    payload, config, request_cells, request_relations, values, inactive, sensitive,
                    draft["field_results"]["packages"]["statement"],
                )
                check_outlet((payload, decode(payload)))
                require(decode(payload)["receiveControls"] == controls, "请求与已核控件不一致")
                approved = approved_names(controls, config, values, web, plan_names, request_cells) if web_profile else None
                lines = request_display(payload, config, values, inactive, fields_summary, web, plan_names, approved) if web_profile else []
                summary = order_summary(values, config, adjustments, excerpts, sources, sensitive, deadline,
                                        package_names, lines)
            except (KeyError, ValueError, TypeError, IndexError, AttributeError):
                error = Stop("请求字段或查表快照无法核实")
                write_preflight_failure(error)
                raise error from None
            except OutletConflict:
                raise
            except Stop as error:
                write_preflight_failure(error)
                if tag_profile and type(error) is Stop:
                    note = f"政策名称：{values['policy_name']}\n优惠类型：{values['benefit_type']}\n未建单：{error}，转人工核对"
                    require(not any(fragment in note for fragment in fragments), reason, CredentialConflict)
                    card = manual_review_card(note)
                    guard.check(card)
                    transport = _Transport(guard.settings, window, clock, guard.sdk)
                    transport.before_send = guard.sdk
                    guard.check(transport.send_card(card))
                raise
            require(window.contains(clock()), "验收窗口已关闭")
            ledger.reserve()
            try:
                preview = {"字段": fields_summary, "通知回执": notices}
                if approved is not None:
                    preview["卡片预览"] = [{**cell, "业务名称": approved.get(cell["controlId"], cell["value"])}
                                          for cell in controls]
                exclusive(directory / f"create-fields-{registration_hash}.json", preview)
                service = FeishuService(guard.settings, window, directory / "create-approvals.sqlite",
                                        process=None, clock=clock, before_send=guard.sdk, http_check=guard.sdk)
                service.transport.before_send = guard.sdk
            except (Exception, KeyboardInterrupt):
                ledger.append("aborted_before_write", allowed_writes=0)
                raise
            # X5 仅供原验收。序 2a 的邮件审批、预览、存档和同意由 #154 共用门禁接入。
            def read_authorizations():
                return decode(private_bytes(directory / "create-authorizations.json"))

            bound_sources = {
                "authorizations": (authorizations, read_authorizations),
                "config": (digest(config_data), lambda: digest(private_bytes(args.config))),
            }
            if tag_profile or "verified_combinations" in snapshot:
                bound_sources.update({
                    "draft_and_material": (digest(draft_data), lambda: digest(private_bytes(args.draft))),
                    "parse_options": (digest(options_data), lambda: digest(options_path.read_bytes())),
                    "settings": (digest(compact(secrets).encode()), lambda: digest(compact(read_settings()).encode())),
                    "login": (digest(login_data), lambda: digest(private_bytes(login_path))),
                })
            else:
                bound_sources["trial_config_present"] = (False, lambda: trial_marker_present(directory))
            local_sources = tuple(bound_sources)
            if tag_profile or "verified_combinations" in snapshot:
                bound_sources.update({
                    "template": (cells, lambda: api.detail(api.read(template_id), template_id)),
                    "relations": (relations, lambda: {key: api.relations(template_id, key) for key in relations}),
                })
            bound_sources.update(platform_sources)
            if tag_profile:
                bound_sources["tags"] = (initial_tag_version, tag_version)

            fingerprints = {key: digest(compact(initial).encode()) for key, (initial, _) in bound_sources.items()}
            source_version = digest(compact(list(fingerprints.items())).encode())

            def current_version():
                check_proof_window()
                # 先核本地授权与配置；撤权后不能继续按旧登记查询平台。
                for key, (_, read) in bound_sources.items():
                    require(digest(compact(read()).encode()) == fingerprints[key], "建单来源或放行登记已变化，需重新审批")
                if tag_profile and not web_profile:
                    require(api.selected_tag_names(evidence["tag_scope"], selected_tags) == values["user_tags"],
                            "所选标签全名已变化")
                # 所有来源的最后一次核对都晚于所有耗时查询。平台读取完成后，再核本地权威版本。
                for key in local_sources:
                    require(digest(compact(bound_sources[key][1]()).encode()) == fingerprints[key],
                            "建单来源或放行登记已变化，需重新审批")
                return source_version

            def readback_tag_names():
                return readback_tag_names_check(api, evidence["tag_scope"], values["user_tags"], selected_tags)

            return service.run_create(lambda stop: run_order(
                ledger, api, create, service, window, payload, summary, controls, config, evidence,
                contact, login_check, stop, packages=values["packages"], company=values["company"], clock=clock,
                check_start_date=check_start_date, source_version=source_version, current_version=current_version,
                tag_names=readback_tag_names if tag_profile else None, approved=approved,
            ))


def main(argv=None):
    if not logging.getLogger().handlers:
        try:
            setup_logging({})
        except OSError:
            return 1
    parser = Arguments(description="Trace #12 X5 群审批后建单及 D15 清理")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--registration", required=True)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("draft", type=Path)
    args = parser.parse_args(argv)
    for name in ("Lark", "httpx", "httpcore", "websockets", "dotenv.main", "urllib3"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    with outlet_scope() as guard:
        try:
            return execute(args, guard)
        except OutletConflict:
            if guard.configuration_checked:
                notice = ("建单请求已发出（凭据冲突），已停止，转人工核对" if guard.started else _MANUAL_NOTICE)
                try:
                    if guard.unknown_reentry:
                        announce_unknown(guard)
                    else:
                        announce_conflict(guard, notice)
                except Exception:
                    pass
            try:
                guard.check(_LOCAL_CONFLICT)
            except OutletConflict:
                return 1
            print(_LOCAL_CONFLICT, file=sys.stderr)
            return 1


@contextmanager
def outlet_scope():
    guard = Outlet()
    scope = _outlet.set(guard)
    previous_factory = logging.getLogRecordFactory()

    def checked_record(*args, **kwargs):
        record = previous_factory(*args, **kwargs)
        if guard.fragments:
            guard.check((record.name, logging.Formatter().format(record)))
        return record

    logging.setLogRecordFactory(checked_record)
    try:
        yield guard
    finally:
        logging.setLogRecordFactory(previous_factory)
        _outlet.reset(scope)


def announce_conflict(guard, notice):
    guard.check(notice)
    transport = _Transport(guard.settings, None, time.time, guard.check_sdk_fields)
    transport.before_send = guard.check_sdk_fields
    transport.announce(notice)


def announce_unknown(guard):
    if guard.unknown_notice_attempted:
        return
    guard.unknown_notice_attempted = True
    try:
        announce_conflict(guard, _UNKNOWN_NOTICE)
    except OutletConflict:
        raise
    except (Exception, KeyboardInterrupt):
        raise Stop("建单结果未知，公告未获确认，需人工对账") from None


def execute(args, guard):
    def output(message, stream):
        guard.check(message)
        print(message, file=stream)

    try:
        success = run(args, Path(".private"))
        guard.require_clear()
        if success:
            output("建单回读一致，D15 删除已核验。", sys.stdout)
            return 0
        output("验收未通过，请核对群公告与私有报告。", stream=sys.stderr)
    except OutletConflict:
        raise
    except CredentialConflict as error:
        try:
            if guard.unknown_reentry:
                announce_unknown(guard)
            else:
                announce_conflict(guard, _MANUAL_NOTICE)
        except OutletConflict:
            raise
        except Exception:
            output("转人工公告发送未获确认，请人工核对。", stream=sys.stderr)
        output(f"已停止：{error}", stream=sys.stderr)
    except Stop as error:
        output(f"已停止：{error}", stream=sys.stderr)
    except KeyboardInterrupt:
        output("执行中断，请核对私有台账。", stream=sys.stderr)
    except Exception:
        output("步骤未获确认，请核对私有台账。", stream=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
