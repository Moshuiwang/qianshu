"""IMAP 只读边界。筛选用 UID，取信只允许 BODY.PEEK。"""

import base64
import imaplib
import re
import ssl
from collections.abc import Callable, Mapping
from contextlib import contextmanager, suppress
from datetime import date, datetime, timedelta, timezone

SUMMARY = "HEADER.FIELDS (FROM SUBJECT MESSAGE-ID IN-REPLY-TO REFERENCES)"
# 060 头部索引（#221）：按 UID 区间只读完整头部，不用服务器 SEARCH。
# 0.6.2 热修（G640）：163 对 HEADER.FIELDS 不返回 Date、并把 From 改写成 ENVELOPE 地址结构，
# 发件人与时刻全部解析为空；改取完整头部 BODY.PEEK[HEADER]（实测 20/20 可解析，平均约 1.6KB/封）。
INDEX_SECTION = "HEADER"
INDEX_QUERY = f"(UID BODY.PEEK[{INDEX_SECTION}])"
INDEX_BATCH = 500  # 每批约 0.8MB（按平均头部 1.6KB 计）
_UID_RANGE = re.compile(r"([1-9][0-9]{0,9}):([1-9][0-9]{0,9})", re.ASCII)
_BODY_QUERY = re.compile(
    r"\(BODY\.PEEK\[(?:HEADER|TEXT|[1-9]\d*(?:\.[1-9]\d*)*(?:\.MIME)?)\]\)",
    re.ASCII,
)
_TOKEN = re.compile(rb'\s*(\(|\)|"(?:[^"\\]|\\.)*"|[^\s()"]+)')
_LIST_ENTRY = re.compile(rb'\(([^()]*)\) (?:NIL|"(?:[^"\\]|\\["\\])") (.+)', re.IGNORECASE)
_LIST_QUOTED_NAME = re.compile(rb'"((?:[^"\\]|\\["\\])*)"')


class MailError(RuntimeError):
    """可记录的邮件错误，内容由本模块固定。"""


class MailUnavailable(MailError):
    """连接或服务器层面读不到（网络、协议、服务器拒绝），不是信件内容或响应形状有问题（G588）。"""


def _number(value, *, zero=False):
    if (not isinstance(value, bytes) or not 1 <= len(value) <= 10 or not value.isdigit()
            or not zero and value.startswith(b"0")):
        raise MailError("IMAP 响应数字无效。")
    number = int(value)
    if number > 0xffffffff:
        raise MailError("IMAP 响应数字越界。")
    return number


def _literal(part):
    if not isinstance(part, tuple) or len(part) != 2 or not all(isinstance(v, bytes) for v in part):
        raise MailError("IMAP literal 形状无效。")
    prefix, raw = part
    marker = re.search(rb"\{([0-9]+)\}\Z", prefix)
    if not marker or _number(marker[1], zero=True) != len(raw):
        raise MailError("IMAP literal 长度无效。")
    return prefix[:marker.start()], raw


def _quoted(value: str) -> str:
    if not value.isascii() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise MailError("IMAP 参数包含不支持的字符。")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _encoded_mailbox_name(value: str) -> str:
    # IMAP4rev1 用 modified UTF-7 表示中文等非 ASCII 文件夹名。
    def encode(match: re.Match[str]) -> str:
        encoded = base64.b64encode(match[0].encode("utf-16-be")).decode("ascii")
        return "&" + encoded.rstrip("=").replace("/", ",") + "-"

    return re.sub(r"[^\x00-\x7f]+", encode, value.replace("&", "&-"))


def _imap_date(value: date) -> str:
    month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"{value.day:02}-{month[value.month - 1]}-{value.year:04}"


class ReadOnlyMailbox:
    """封装已认证连接，只开放 LIST、EXAMINE 和受限的 UID 读取。"""

    def __init__(self, connection: imaplib.IMAP4) -> None:
        self._connection = connection
        self.imap_commands = 0  # 本连接发出的 IMAP 命令数（060 每轮新建连接，即每轮计数）
        checked = type(self)._checked

        def counted(call: Callable, *args, **kwargs) -> list:
            self.imap_commands += 1
            return checked(call, *args, **kwargs)

        # 实例上计数；类上的 _checked 仍是静态方法，可单独调用。
        self._checked = counted

    @staticmethod
    def _checked(call: Callable, *args, **kwargs) -> list:
        try:
            status, data = call(*args, **kwargs)
        except (imaplib.IMAP4.error, OSError):
            raise MailUnavailable("IMAP 读取失败。") from None
        except (TypeError, IndexError, ValueError, OverflowError):
            # 回包解析类异常不算连接层读不到，照旧按形状问题处理（G588 审核 P2-2）。
            raise MailError("IMAP 读取失败。") from None
        if status != "OK":
            raise MailUnavailable("IMAP 读取被服务器拒绝。")
        if not isinstance(data, (list, tuple)):
            raise MailError("IMAP 响应形状无效。")
        return data

    def select(self, folder: str, *, readonly: bool = True) -> int:
        if readonly is not True:
            raise MailError("拒绝以可写方式打开邮箱文件夹。")
        return self._examine(_encoded_mailbox_name(folder))

    def _examine(self, encoded_folder: str) -> int:
        data = self._checked(self._connection.select, _quoted(encoded_folder), readonly=True)
        if len(data) != 1:
            raise MailError("IMAP 文件夹计数无效。")
        return _number(data[0], zero=True)

    def sent_folder(self, config: Mapping[str, str]) -> str | None:
        """返回已发送文件夹的 IMAP 编码名称，多候选且无法选定时返回 None。"""
        names = set()
        for row in self._checked(self._connection.list):
            if row in (None, b""):
                continue
            if isinstance(row, tuple):
                _literal(row)
                prefix = row[0]
            elif isinstance(row, bytes):
                prefix = row
            else:
                raise MailError("IMAP 文件夹列表形状无效。")
            entry = _LIST_ENTRY.fullmatch(prefix)
            if entry is None:
                raise MailError("IMAP 返回了无法解析的文件夹列表。")
            flags = entry[1].lower().split()
            if isinstance(row, tuple) and not re.fullmatch(rb"\{[0-9]+\}", entry[2]):
                raise MailError("IMAP 文件夹 literal 无效。")
            if rb"\sent" not in flags:
                continue
            name = entry[2]
            if isinstance(row, tuple) and re.fullmatch(rb"\{[0-9]+\}", name):
                name = row[1]
            elif quoted := _LIST_QUOTED_NAME.fullmatch(name):
                name = re.sub(rb'\\(["\\])', rb'\1', quoted[1])
            elif not re.fullmatch(rb'[^\s(){%*"\\]+', name):
                raise MailError("IMAP 返回的已发送文件夹名称无效。")
            if not name or not name.isascii():
                raise MailError("IMAP 返回的已发送文件夹名称无效。")
            names.add(name.decode("ascii"))
        fallback = config.get("MAIL_SENT_FOLDER", "")
        if len(names) > 1:
            folder = _encoded_mailbox_name(fallback)
            if folder not in names:
                return None
        elif names:
            folder = next(iter(names))
        else:
            if not fallback.strip():
                raise MailError("IMAP 未返回带 \\Sent 属性的文件夹，请配置 MAIL_SENT_FOLDER。")
            folder = _encoded_mailbox_name(fallback)
        inbox = _encoded_mailbox_name(config.get("MAIL_FOLDER") or "INBOX")
        if folder.casefold() == inbox.casefold():
            raise MailError("已发送文件夹须与收件箱独立。")
        return folder

    def _read_uid(self, command: str, *args: str) -> list:
        if any("\r" in arg or "\n" in arg or "\x00" in arg for arg in args):
            raise MailError("拒绝含控制字符的 IMAP 指令。")
        if command == "FETCH":
            uid, query = args
            span = _UID_RANGE.fullmatch(uid)
            if span is not None:
                # UID 区间只用于索引头部，且只能是 BODY.PEEK[HEADER]（不改已读位）。
                if query != INDEX_QUERY or int(span[2]) > 0xffffffff or int(span[1]) > int(span[2]):
                    raise MailError("拒绝可能修改已读状态的 IMAP 取信指令。")
            elif (
                not re.fullmatch(r"[1-9][0-9]{0,9}", uid) or int(uid) > 0xffffffff
                or query not in {f"(BODY.PEEK[{SUMMARY}])", "(BODYSTRUCTURE)"}
                and not _BODY_QUERY.fullmatch(query)
            ):
                raise MailError("拒绝可能修改已读状态的 IMAP 取信指令。")
        elif command != "SEARCH":
            raise MailError("拒绝非只读 IMAP 指令。")
        return self._checked(self._connection.uid, command, *args)

    def _search(self, *criteria: str) -> tuple[int, ...]:
        values = self._read_uid("SEARCH", *criteria)
        if len(values) != 1 or not isinstance(values[0], bytes):
            raise MailError("IMAP 搜索结果无效。")
        uids = values[0].split()
        return tuple(sorted({_number(uid) for uid in uids}))

    def snapshot(self, folder):
        return self._snapshot(self.select(folder))

    def examine_snapshot(self, encoded_folder: str) -> tuple[int, int, int]:
        """按已编码的文件夹名只读打开，返回 (UIDVALIDITY, UIDNEXT, 邮件数)。"""
        return self._snapshot(self._examine(encoded_folder))

    def header_range(self, first: int, last: int) -> list[tuple[int, bytes]]:
        """按 UID 闭区间只读取完整头部（BODY.PEEK[HEADER]），不改已读位、不用 SEARCH。

        区间内不存在的 UID 服务器不返回；返回值按 UID 升序。
        """
        if not 1 <= first <= last <= 0xffffffff:
            raise MailError("IMAP 头部区间无效。")
        data = self._read_uid("FETCH", f"{first}:{last}", INDEX_QUERY)
        head = re.compile(rb"([0-9]+) \((?:UID ([0-9]+) )?BODY\[HEADER\] ", re.I)
        tail = re.compile(rb"(?: UID ([0-9]+))?\)", re.I)
        rows: dict[int, bytes] = {}
        index = 0
        while index < len(data):
            part = data[index]
            if part in (None, b"", b")"):
                index += 1
                continue
            if not isinstance(part, tuple):
                raise MailError("头部响应形状无效。")
            prefix, raw = _literal(part)
            match = head.fullmatch(prefix)
            after = data[index + 1] if index + 1 < len(data) else None
            ending = tail.fullmatch(after) if isinstance(after, bytes) else None
            if match is None or ending is None:
                raise MailError("头部响应形状无效。")
            _number(match[1])
            values = [v for v in (match[2], ending[1]) if v]
            if len(values) != 1:
                raise MailError("头部响应缺少 UID。")
            uid = _number(values[0])
            if not first <= uid <= last or uid in rows:
                raise MailError("头部响应 UID 越界或重复。")
            rows[uid] = raw
            index += 2
        return sorted(rows.items())

    def uid_list(self, first: int) -> tuple[int, ...]:
        """只读列出 UID 不小于 first 的现有邮件 UID（升序）：一次 `UID FETCH first:* (UID)`。

        不用 SEARCH、不取正文、不改标志。`first:*` 在 first 大于最大 UID 时服务器会返回最后一封，这里按 first 过滤。
        """
        if not 1 <= first <= 0xffffffff:
            raise MailError("IMAP UID 起点无效。")
        data = self._checked(self._connection.uid, "FETCH", f"{first}:*", "(UID)")
        item = re.compile(rb"([0-9]+) \((.*)\)", re.S)
        uids = set()
        for part in data:
            if part in (None, b""):
                continue
            match = item.fullmatch(part) if isinstance(part, bytes) else None
            if match is None:
                raise MailError("UID 列表响应形状无效。")
            _number(match[1])
            found = re.findall(rb"(?:^|\s)UID ([0-9]+)(?=\s|$)", match[2], re.I)
            if len(found) != 1:
                raise MailError("UID 列表响应缺少 UID。")
            uid = _number(found[0])
            if uid >= first:
                uids.add(uid)
        return tuple(sorted(uids))

    def _snapshot(self, exists):
        def number(key):
            try:
                name, values = self._connection.response(key)
            except (imaplib.IMAP4.error, OSError, IndexError, TypeError, ValueError, OverflowError):
                raise MailError("邮箱代次或水位不可读。") from None
            if name != key or not isinstance(values, (tuple, list)) or len(values) != 1:
                raise MailError("邮箱代次或水位不可读。")
            return _number(values[0])
        return number("UIDVALIDITY"), number("UIDNEXT"), exists

    def interval(self, first, last):
        if first > last:
            return ()
        uids = self._search("UID", f"{first}:{last}")
        if any(not first <= uid <= last for uid in uids):
            raise MailError("邮箱返回区间外的定位。")
        return uids

    def checked_section(self, uid, section):
        data = self._read_uid("FETCH", str(uid), f"(BODY.PEEK[{section}])")
        # UID 可以出现在 literal 前面或后面，只接受单个完整 FETCH。
        if len(data) != 2 or not isinstance(data[0], tuple) or not isinstance(data[1], bytes):
            raise MailError("取信响应不完整。")
        prefix, raw = _literal(data[0])
        pattern = rb"([0-9]+) \((?:UID ([0-9]+) )?BODY\[" + re.escape(section.encode("ascii")) + rb"\] "
        head = re.fullmatch(pattern, prefix, re.I)
        tail = re.fullmatch(rb"(?: UID ([0-9]+))?\)", data[1], re.I)
        if not head or not tail or [v for v in (head[2], tail[1]) if v] != [str(uid).encode()]:
            raise MailError("取信响应与位置或段长度不符。")
        _number(head[1])
        return raw

    def marked(self, marker: str, approver: str) -> tuple[int, ...]:
        # 部分服务器（X7 实测）的 SUBJECT / FROM / HEADER 搜索恒返回空，只有日期条件可用。
        # 这里只按日期取近两天的候选，标题、发件人和回复头由调用方逐封解码核对。
        _quoted(marker), _quoted(approver)  # 先拒绝控制字符。
        since = datetime.now(timezone.utc).date() - timedelta(days=1)
        return self._search("SINCE", _imap_date(since))

    def replies(self, message_id: str) -> tuple[int, ...]:
        quoted_id = _quoted(message_id)
        return self._search("OR", "HEADER", "In-Reply-To", quoted_id,
                            "HEADER", "References", quoted_id)

    def dated(self, since: date, before: date) -> tuple[int, ...]:
        return self._search("SINCE", _imap_date(since), "BEFORE", _imap_date(before))

    def seen(self) -> tuple[int, ...]:
        return self._search("SEEN")

    def section(self, uid: int, section: str) -> bytes:
        data = self._read_uid("FETCH", str(uid), f"(BODY.PEEK[{section}])")
        # 服务器的 FETCH 响应会省略 PEEK。
        response = re.compile(rb"(?:^|[ (])BODY\[" + re.escape(section.encode("ascii")) + rb"\] $", re.I)
        literals = []
        for part in data:
            if isinstance(part, bytes):
                continue
            prefix, raw = _literal(part)
            if response.search(prefix):
                literals.append(raw)
        if len(literals) != 1:
            raise MailError("IMAP 没有返回请求的邮件段。")
        return literals[0]

    def structure(self, uid: int) -> list:
        data = self._read_uid("FETCH", str(uid), "(BODYSTRUCTURE)")
        # imaplib 将 IMAP literal 拆成 (前缀, 值)，之后还有普通响应片段。
        parts = []
        for part in data:
            if isinstance(part, tuple):
                prefix, value = _literal(part)
                escaped = value.replace(b"\\", b"\\\\").replace(b'"', b'\\"')
                parts.append(prefix + b'"' + escaped + b'"')
            elif isinstance(part, bytes):
                parts.append(part)
            else:
                raise MailError("IMAP 邮件结构形状无效。")
        match = re.search(rb"\bBODYSTRUCTURE\s+(\(.*)", b" ".join(parts), re.IGNORECASE | re.DOTALL)
        if match is None:
            raise MailError("IMAP 没有返回邮件结构。")

        stack: list[list] = []
        end = 0
        for token in _TOKEN.finditer(match[1]):
            if token.start() != end:
                break
            end = token.end()
            value = token[1]
            if value == b"(":
                stack.append([])
                if len(stack) > 64:
                    break
            elif value == b")" and stack:
                node = stack.pop()
                if not stack:
                    return node
                stack[-1].append(node)
            elif stack:
                stack[-1].append(value[1:-1] if value.startswith(b'"') else value)
        raise MailError("IMAP 返回的邮件结构无效。")


@contextmanager
def connect(config: Mapping[str, str], factory: Callable = imaplib.IMAP4_SSL):
    connection = None
    try:
        try:
            host = config["MAIL_HOST"]
            port = int(config["MAIL_PORT"])
            user = _quoted(config["MAIL_USER"])
            password = config["MAIL_PASSWORD"]
            _quoted(password)  # login 自行加引号，先拒绝控制字符。
            if not host or not 1 <= port <= 65535 or password == "":
                raise ValueError
        except (KeyError, ValueError):
            raise MailError("请配置有效的 IMAP 连接参数。") from None

        try:
            connection = factory(host, port, ssl_context=ssl.create_default_context(), timeout=20)
            connection.debug = 0
            status, _ = connection.login(user, password)
            if status != "OK":
                raise MailError("IMAP 认证被服务器拒绝。")
        except (imaplib.IMAP4.error, OSError, ValueError, OverflowError):
            raise MailError("无法建立 IMAP 会话。") from None
        yield ReadOnlyMailbox(connection)
    finally:
        if connection is not None:
            with suppress(imaplib.IMAP4.error, OSError):
                connection.shutdown()


class TrialMailbox(ReadOnlyMailbox):
    def read_seen(self, uid):
        seen = self._search("UID", str(uid), "SEEN")
        if seen == (uid,):
            return True
        if seen or self._search("UID", str(uid), "UNSEEN") != (uid,):
            raise MailError("已读位置无效。")
        return False

    def check_seen(self, uid, expected):
        if self._search("UID", str(uid), "SEEN" if expected else "UNSEEN") != (uid,):
            raise MailError("已读位置或状态变化。")

    def _read_uid(self, command, *args):
        data = super()._read_uid(command, *args)
        if command != "FETCH" or args[1] != "(BODYSTRUCTURE)":
            return data
        # 校验同一响应的外壳。literal 替换成固定引号串，内容不能冒充外层 UID。
        fragments = []
        for part in data:
            if isinstance(part, bytes):
                fragments.append(part)
            else:
                prefix, _ = _literal(part)
                fragments.append(prefix + b'""')
        wire = b" ".join(fragments)
        prefix = re.match(rb"([0-9]+) \((?:UID ([0-9]+) )?BODYSTRUCTURE\s+(?=\()", wire, re.I)
        if prefix:
            _number(prefix[1])
            depth, end = 0, prefix.end()
            for token in _TOKEN.finditer(wire, end):
                if token.start() != end:
                    break
                end = token.end()
                depth += (token[1] == b"(") - (token[1] == b")")
                if depth == 0:
                    suffix = re.fullmatch(rb"\s*(?:UID ([0-9]+)\s*)?\)", wire[end:], re.I)
                    if suffix and [v for v in (prefix[2], suffix[1]) if v] == [args[0].encode()]:
                        return data
                    break
        raise MailError("邮件结构与请求位置不符。")


@contextmanager
def trial_connect(config):
    with connect(config) as mailbox:
        yield TrialMailbox(mailbox._connection)
