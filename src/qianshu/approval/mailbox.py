"""收信邮箱只读访问与本地头部索引（#221 §6.2 第 1 项）。

- 「已发送」「收件箱」各按 UID 增量只取头部，本地建 Message-ID → (文件夹, UIDVALIDITY, UID) 索引；
  不用服务器 SEARCH（#66 实测本服务器搜索恒为空）。
- UIDVALIDITY 变化：清空该文件夹索引，只读重建，发一次提示；不冻结、不停摆。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager

from ..mail.imap import INDEX_BATCH, MailError, ReadOnlyMailbox, _encoded_mailbox_name, connect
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
        current, _, _ = self._mailbox.examine_snapshot(self._folders[folder])
        if current != uidvalidity:
            raise MailError("邮箱编号有效期已变化，下轮重建索引。")
        raw_headers = self._mailbox.section(uid, "HEADER")
        return body_parts(self._mailbox, uid, raw_headers)


@contextmanager
def imap_reader(config: Mapping[str, str], factory: Callable | None = None) -> Iterator[ImapMailReader]:
    kwargs = {} if factory is None else {"factory": factory}
    with connect(config, **kwargs) as mailbox:
        yield ImapMailReader(mailbox, config)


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
