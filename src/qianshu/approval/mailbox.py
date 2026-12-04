"""收信邮箱只读访问与本地头部索引（#221 §6.2 第 1 项）。

- 「已发送」「收件箱」各按 UID 增量只取头部，本地建 Message-ID → (文件夹, UIDVALIDITY, UID) 索引；
  先用 `UID FETCH n:* (UID)` 列出现有 UID，再按封数分批取头部（0.6.1，G640）；
  不用服务器 SEARCH（#66 实测本服务器搜索恒为空）。
- UIDVALIDITY 变化：清空该文件夹索引，只读重建，发一次提示；不冻结、不停摆。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone

from ..mail.imap import INDEX_BATCH, MailError, MailUnavailable, ReadOnlyMailbox, _encoded_mailbox_name, connect
from ..mail.message import body_parts, headers, in_reply_to, is_attachment, is_body_text, message_id, sender, sent_at
from .ledger import HeaderRow, Ledger
from .ports import MailboxRebuilt, MailReader, NotBuilt

FOLDER_LABELS = {"sent": "已发送", "inbox": "收件箱"}
BAD_HEADER = "头部读不出，交人工"


def ledger_now() -> datetime:
    return datetime.now(timezone.utc)


class ImapMailReader:
    """MailReader 的 IMAP 实现：只 EXAMINE、只 BODY.PEEK。"""

    def __init__(self, mailbox: ReadOnlyMailbox, config: Mapping[str, str]) -> None:
        self._mailbox = mailbox
        sent = mailbox.sent_folder(config)
        if sent is None:
            raise MailError("已发送文件夹无法唯一确定，请配置 MAIL_SENT_FOLDER。")
        self._folders = {"sent": sent, "inbox": _encoded_mailbox_name(config.get("MAIL_FOLDER") or "INBOX")}

    def status(self, folder: str) -> tuple[int, int]:
        uidvalidity, uidnext, _ = self._mailbox.examine_snapshot(self._folders[folder])
        return uidvalidity, uidnext

    @property
    def commands(self) -> int:
        """本连接已发出的 IMAP 命令数（每轮新建连接，即本轮计数）。"""
        return self._mailbox.imap_commands

    def uids(self, folder: str, first: int) -> list[int]:
        _, uidnext, exists = self._mailbox.examine_snapshot(self._folders[folder])
        if exists == 0 or first >= uidnext:
            return []
        return list(self._mailbox.uid_list(first))

    def headers(self, folder: str, first: int, last: int) -> list[tuple[int, bytes]]:
        self._mailbox.examine_snapshot(self._folders[folder])
        return self._mailbox.header_range(first, last)

    def body_parts(self, folder: str, uidvalidity: int, uid: int) -> tuple[tuple[str, str], ...]:
        self._check(folder, uidvalidity)
        raw_headers = self._mailbox.section(uid, "HEADER")
        return body_parts(self._mailbox, uid, raw_headers)

    def attachments(self, folder: str, uidvalidity: int, uid: int) -> tuple[tuple[str, int], ...]:
        self._check(folder, uidvalidity)
        mime: dict[str, object] = {}

        def read_mime(section: str):
            if section not in mime:
                raw = self._mailbox.section(uid, f"{section}.MIME" if section else "HEADER")
                mime[section] = headers(raw)
            return mime[section]

        try:
            return unparsed_parts(self._mailbox.structure(uid), read_mime)
        except MailError:
            raise
        except Exception:
            raise MailError("无法解析邮件段头部。") from None

    def _check(self, folder: str, uidvalidity: int) -> None:
        current, _, _ = self._mailbox.examine_snapshot(self._folders[folder])
        if current != uidvalidity:
            # 整箱层面的变化：按连接层失败整轮重试，下轮重建索引。
            raise MailUnavailable("邮箱编号有效期已变化，下轮重建索引。")


@contextmanager
def imap_reader(config: Mapping[str, str], factory: Callable | None = None) -> Iterator[ImapMailReader]:
    kwargs = {} if factory is None else {"factory": factory}
    with connect(config, **kwargs) as mailbox:
        yield ImapMailReader(mailbox, config)


# 签名小图阈值（审核 #3，按 #225 离线 161 封申请统计）：图片编码后大小 758 / 2526 字节各 1 张（签名区图标），
# 业务图片最小 8802 字节，其余多在 10 万字节以上。取 5000：明显低于业务截图。大小不明的按业务图片。
SMALL_IMAGE_OCTETS = 5_000
_IGNORED_TYPES = {"application/pkcs7-signature", "application/x-pkcs7-signature"}


def _text(value) -> str:
    return value.decode("ascii", "replace").lower() if isinstance(value, bytes) else ""


def unparsed_parts(node: list, read_mime: Callable[[str], object]) -> tuple[tuple[str, int], ...]:
    """从 BODYSTRUCTURE 列出解析不了的业务附件与内嵌图片：(类型, 编码后字节数)。

    正文用的文本段不计，判定读该段 MIME 头后交 `mail.message.is_body_text`（与正文读取共用，
    文件名按标准库 get_filename 解析，含 RFC 2231 分段编码；第三轮 D 项）；签名小图（image/*、编码后小于 5000 字节，
    且带 Content-ID 或非附件）与 S/MIME 签名排除。
    结构无法识别时按「有附件」处理（返回一项 unknown）。
    """
    found: list[tuple[str, int]] = []

    def walk(part, section: str) -> None:
        if not isinstance(part, list) or not part:
            found.append(("unknown", 0))
            return
        if isinstance(part[0], list):
            children = []
            for child in part:
                if not isinstance(child, list):
                    break
                children.append(child)
            subtype = _text(part[len(children)]) if len(part) > len(children) else ""
            # multipart 扩展字段：参数、Content-Disposition、语言、位置（第四轮：容器节点也查）。
            disposition = part[len(children) + 2] if len(part) > len(children) + 2 else None
            marked = isinstance(disposition, list) and disposition and isinstance(disposition[0], bytes) and (
                disposition[0].upper() == b"ATTACHMENT"
                or (len(disposition) > 1 and isinstance(disposition[1], list)
                    and any(isinstance(key, bytes) and key.upper().startswith(b"FILENAME")
                            for key in disposition[1][::2])))
            if marked or (section and is_attachment(read_mime(section))):
                # 容器标了附件或带文件名：整棵子树按附件。
                found.append((f"multipart/{subtype}", 0))
                return
            for index, child in enumerate(children, 1):
                walk(child, f"{section}.{index}" if section else str(index))
            return
        kind = f"{_text(part[0])}/{_text(part[1]) if len(part) > 1 else ''}"
        try:
            size = int(part[6]) if len(part) > 6 and isinstance(part[6], bytes) else 0
        except ValueError:
            size = 0
        dispositions = [item for item in part[7:] if isinstance(item, list) and item and isinstance(item[0], bytes)
                        and item[0].upper() in (b"ATTACHMENT", b"INLINE")]
        attachment = any(item[0].upper() == b"ATTACHMENT" for item in dispositions)
        # Content-Disposition 带文件名（含 inline; filename=…）也按附件（审核 #12）。
        filename = any(len(item) > 1 and isinstance(item[1], list)
                       and any(isinstance(key, bytes) and key.upper() in (b"FILENAME", b"FILENAME*")
                               for key in item[1][::2]) for item in dispositions)
        params = part[2] if len(part) > 2 and isinstance(part[2], list) else []
        named = any(isinstance(key, bytes) and key.upper() == b"NAME" for key in params[::2])
        if kind in ("text/plain", "text/html") and not attachment and not named and not filename \
                and is_body_text(read_mime(section)):
            return
        if kind in _IGNORED_TYPES:
            return
        content_id = len(part) > 3 and isinstance(part[3], bytes) and part[3].upper() != b"NIL"
        if kind.startswith("image/") and 0 < size < SMALL_IMAGE_OCTETS and (content_id or not attachment):
            return
        found.append((kind, size))

    walk(node, "")
    return tuple(found)


def header_row(folder: str, uid: int, raw: bytes) -> HeaderRow:
    parsed = headers(raw)
    return HeaderRow(folder, uid, message_id(parsed), in_reply_to(parsed), sender(parsed).casefold(), sent_at(parsed))


def sync_index(reader: MailReader, ledger: Ledger, report: Callable, *, batch: int = INDEX_BATCH,
               added: dict[str, int] | None = None, parsed: dict[str, int] | None = None) -> dict[str, int]:
    """把两个文件夹的头部索引补到最新，返回各文件夹当前 UIDVALIDITY；added 非空时写入各文件夹本轮新增封数，
    parsed 非空时写入其中解析出发件人的封数（0.6.2，G659）。

    0.6.1 热修（G640）：先一次只读列出水位以上的现有 UID，再按封数每 batch 封读一次头部，
    水位推进到本批最大 UID + 1。邮箱 UID 稀疏且量级到 10 位时，不再按 UID 区间空扫。
    """
    validity = {}
    for folder in ("sent", "inbox"):
        uidvalidity, uidnext = reader.status(folder)
        state = ledger.folder_state(folder)
        if state is None or state[0] != uidvalidity:
            ledger.reset_folder(folder, uidvalidity)
            if state is not None:
                report(MailboxRebuilt(FOLDER_LABELS[folder]))
            state = (uidvalidity, 1)
        elif state[1] > 1 and ledger.header_count(folder) == 0:
            # 台账自愈：0.6.0 按 UID 区间空扫时水位已推进、索引仍空；从头列 UID，不漏更早的真实邮件。
            state = (uidvalidity, 1)
        elif (ledger.header_count(folder) > 0 and not ledger.has_sender(folder)
              and ledger.notice_once(f"sender-heal:{folder}:{uidvalidity}", ledger_now())):
            # 台账自愈（0.6.2，G640）：0.6.1 按 HEADER.FIELDS 建的索引发件人全空；每个编号有效期至多重建一次。
            ledger.reset_folder(folder, uidvalidity)
            state = (uidvalidity, 1)
        first = state[1]
        new = senders = 0
        if added is not None:
            added[folder] = 0
        if parsed is not None:
            parsed[folder] = 0
        uids = sorted({uid for uid in reader.uids(folder, first) if uid >= first}) if first < uidnext else []
        for start in range(0, len(uids), batch):
            chunk = uids[start:start + batch]
            rows = []
            for uid, raw in reader.headers(folder, chunk[0], chunk[-1]):
                try:
                    rows.append(header_row(folder, uid, raw))
                except MailUnavailable:
                    raise
                except Exception:
                    # 单封头部读不出：登记交人工、提示一次后跳过，水位照常推进（审核 #5）。
                    if ledger.notice_once(f"bad-header:{folder}:{uidvalidity}:{uid}", ledger_now()):
                        report(NotBuilt(f"{FOLDER_LABELS[folder]} UID {uid}", None, (("整封", BAD_HEADER),)))
            ledger.store_headers(folder, uidvalidity, rows, chunk[-1] + 1)
            new += len(rows)
            senders += sum(1 for row in rows if row.sender)
            if added is not None:
                added[folder] = new  # 逐批更新：本轮中途断开时日志仍反映已入索引的封数
            if parsed is not None:
                parsed[folder] = senders
        validity[folder] = uidvalidity
    return validity
