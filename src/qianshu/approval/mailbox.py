"""收信邮箱只读访问与本地头部索引（#221 §6.2 第 1 项）。

- 「已发送」「收件箱」各按 UID 增量只取头部，本地建 Message-ID → (文件夹, UIDVALIDITY, UID) 索引；
  不用服务器 SEARCH（#66 实测本服务器搜索恒为空）。
- UIDVALIDITY 变化：清空该文件夹索引，只读重建，发一次提示；不冻结、不停摆。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager

from ..mail.imap import INDEX_BATCH, MailError, MailUnavailable, ReadOnlyMailbox, _encoded_mailbox_name, connect
from ..mail.message import body_parts, headers, in_reply_to, message_id, sender, sent_at
from .ledger import HeaderRow, Ledger
from .ports import MailboxRebuilt, MailReader

FOLDER_LABELS = {"sent": "已发送", "inbox": "收件箱"}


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

    def headers(self, folder: str, first: int, last: int) -> list[tuple[int, bytes]]:
        self._mailbox.examine_snapshot(self._folders[folder])
        return self._mailbox.header_range(first, last)

    def body_parts(self, folder: str, uidvalidity: int, uid: int) -> tuple[tuple[str, str], ...]:
        self._check(folder, uidvalidity)
        raw_headers = self._mailbox.section(uid, "HEADER")
        return body_parts(self._mailbox, uid, raw_headers)

    def attachments(self, folder: str, uidvalidity: int, uid: int) -> tuple[tuple[str, int], ...]:
        self._check(folder, uidvalidity)
        return unparsed_parts(self._mailbox.structure(uid))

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


SMALL_IMAGE_OCTETS = 30_000
_IGNORED_TYPES = {"application/pkcs7-signature", "application/x-pkcs7-signature"}


def _text(value) -> str:
    return value.decode("ascii", "replace").lower() if isinstance(value, bytes) else ""


def unparsed_parts(node: list) -> tuple[tuple[str, int], ...]:
    """从 BODYSTRUCTURE 列出解析不了的业务附件与内嵌图片：(类型, 编码后字节数)。

    正文用的 text/plain、text/html（非附件）不计；签名小图（image/* 且小于 30000 字节）与 S/MIME 签名排除。
    结构无法识别时按「有附件」处理（返回一项 unknown）。
    """
    found: list[tuple[str, int]] = []

    def walk(part) -> None:
        if not isinstance(part, list) or not part:
            found.append(("unknown", 0))
            return
        if isinstance(part[0], list):
            for child in part:
                if isinstance(child, list):
                    walk(child)
                else:
                    break
            return
        kind = f"{_text(part[0])}/{_text(part[1]) if len(part) > 1 else ''}"
        try:
            size = int(part[6]) if len(part) > 6 and isinstance(part[6], bytes) else 0
        except ValueError:
            size = 0
        attachment = any(isinstance(item, list) and item and isinstance(item[0], bytes)
                         and item[0].upper() == b"ATTACHMENT" for item in part[7:])
        params = part[2] if len(part) > 2 and isinstance(part[2], list) else []
        named = any(isinstance(key, bytes) and key.upper() == b"NAME" for key in params[::2])
        if kind in ("text/plain", "text/html") and not attachment and not named:
            return
        if kind in _IGNORED_TYPES:
            return
        if kind.startswith("image/") and not attachment and 0 < size < SMALL_IMAGE_OCTETS:
            return
        found.append((kind, size))

    walk(node)
    return tuple(found)


def header_row(folder: str, uid: int, raw: bytes) -> HeaderRow:
    parsed = headers(raw)
    return HeaderRow(folder, uid, message_id(parsed), in_reply_to(parsed), sender(parsed).casefold(), sent_at(parsed))


def sync_index(reader: MailReader, ledger: Ledger, report: Callable, *, batch: int = INDEX_BATCH) -> dict[str, int]:
    """把两个文件夹的头部索引补到最新，返回各文件夹当前 UIDVALIDITY。"""
    validity = {}
    for folder in ("sent", "inbox"):
        uidvalidity, uidnext = reader.status(folder)
        state = ledger.folder_state(folder)
        if state is None or state[0] != uidvalidity:
            ledger.reset_folder(folder, uidvalidity)
            if state is not None:
                report(MailboxRebuilt(FOLDER_LABELS[folder]))
            state = (uidvalidity, 1)
        first = state[1]
        while first < uidnext:
            last = min(uidnext - 1, first + batch - 1)
            rows = [header_row(folder, uid, raw) for uid, raw in reader.headers(folder, first, last)]
            ledger.store_headers(folder, uidvalidity, rows, last + 1)
            first = last + 1
        validity[folder] = uidvalidity
    return validity
