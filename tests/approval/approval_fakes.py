"""060 主路测试替身：合成邮件、假邮箱、假明道云 / 存档 / 汇报 / 解析。全部为合成数据。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

from qianshu.approval import Engine, Ledger
from qianshu.approval.ports import (
    TEST_PREFIX, Comparison, shift_to_today, Created, Deleted, FieldComparison, Link, Match, Mode, Parsed, Plan, PlanItem,
)
from qianshu.config import ApprovalSettings
from qianshu.mail.imap import MailError, MailUnavailable

OWNER = "owner@example.com"
OTHER = "colleague@example.com"
APPLICANT = "applicant@example.org"
T0 = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)


def raw_headers(mid: str, sender: str, when: datetime, reply_to: str | None = None) -> bytes:
    lines = [f"Message-ID: {mid}", f"From: Someone <{sender}>", f"Date: {format_datetime(when)}"]
    if reply_to:
        lines.append(f"In-Reply-To: {reply_to}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


@dataclass
class Folder:
    uidvalidity: int = 7
    messages: dict[int, tuple[bytes, tuple]] = field(default_factory=dict)

    @property
    def uidnext(self) -> int:
        return max(self.messages, default=0) + 1


class FakeMail:
    def __init__(self) -> None:
        self.folders = {"sent": Folder(), "inbox": Folder()}
        self.fail = False
        self.header_calls = 0
        self.uid_calls = 0
        self.body_calls = 0
        self.commands = 0  # 合成 IMAP 命令数（每轮由 open() 清零）
        self.attachments_by_mid: dict[str, list] = {}
        self.broken: dict[str, Exception] = {}

    def add(self, folder: str, mid: str, sender: str, when: datetime, body: str = "",
            reply_to: str | None = None, kind: str = "text/plain", parts: tuple | None = None) -> int:
        box = self.folders[folder]
        uid = box.uidnext
        if parts is None:
            parts = ((kind, body),) if body else ()
        box.messages[uid] = (raw_headers(mid, sender, when, reply_to), parts, mid)
        return uid

    def application(self, mid: str, text: str = "申请正文：合成政策一条", when: datetime = T0) -> None:
        self.add("inbox", mid, APPLICANT, when - timedelta(hours=2), text)

    def reply(self, mid: str, to: str, text: str = "同意", when: datetime = T0, sender: str = OWNER,
              raw: bool = False) -> None:
        """合成回复默认带新客户端的「---- 回复的原邮件 ----」分隔线与原文（审核 #10：无分隔即切不准）。"""
        body = text if raw else f"{text}\n\n---- 回复的原邮件 ----\n合成原文第一行\n"
        self.add("sent", mid, sender, when, body, reply_to=to)

    # MailReader
    def status(self, folder):
        if self.fail:
            raise MailUnavailable("合成读失败")
        self.commands += 1
        box = self.folders[folder]
        return box.uidvalidity, box.uidnext

    def uids(self, folder, first):
        self.uid_calls += 1
        self.commands += 1
        return [uid for uid in sorted(self.folders[folder].messages) if uid >= first]

    def headers(self, folder, first, last):
        self.header_calls += 1
        self.commands += 1
        box = self.folders[folder]
        return [(uid, box.messages[uid][0]) for uid in sorted(box.messages) if first <= uid <= last]

    def body_parts(self, folder, uidvalidity, uid):
        self.body_calls += 1
        self.commands += 1
        box = self.folders[folder]
        if box.uidvalidity != uidvalidity:
            raise MailUnavailable("编号有效期变化")
        error = self.broken.get(box.messages[uid][2])
        if error is not None:
            raise error
        return box.messages[uid][1]

    def attachments(self, folder, uidvalidity, uid):
        box = self.folders[folder]
        return tuple(self.attachments_by_mid.get(box.messages[uid][2], ()))

    @contextmanager
    def open(self):
        if self.fail:
            raise MailUnavailable("合成连接失败")
        self.commands = 0
        yield self


class FakeParser:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.todays: list = []
        self.result = None

    def parse(self, text, today):
        self.calls.append(text)
        self.todays.append(today)
        if self.result is not None:
            return self.result
        return Parsed(("草稿",), country="甲国", original_dates=(("2026-06-01", "2026-06-30"),))


def item(key="1", name="甲国-合成政策", **kw) -> PlanItem:
    base = dict(key=key, name=name, country="甲国", policy_type="定向", benefit_type="充值赠送",
                values={"policy_name": name, "gift_days": 3, "start_date": "2026-06-01",
                        "end_date": "2026-06-30"}, buildable=True)
    base.update(kw)
    return PlanItem(**base)


class FakeMingdao:
    def __init__(self) -> None:
        self.items = [item()]
        self.calls: list[tuple] = []
        self.create_result = None
        self.readback_result = Match()
        self.delete_result = Deleted()
        self.lookup_result = None
        self.compare_result = None
        self.enforce_start = False
        self.existing_names: dict[str, str] = {}
        self._next = 100

    def plan(self, drafts, mode, country, today, original_dates=()):
        self.calls.append(("plan", mode, today))
        self.original_dates = original_dates
        items = list(self.items)
        if mode is Mode.TEST:
            shifted = []
            for index, i in enumerate(items):
                draft = min(index, len(original_dates) - 1) if original_dates else None
                base = tuple(original_dates[draft]) if draft is not None else (
                    i.values["start_date"], i.values["end_date"])
                start, end, days = shift_to_today(base[0], base[1], today)
                i = replace(i, name=TEST_PREFIX + i.name, shift_days=days, original_start=base[0],
                            original_end=base[1], draft_index=draft,
                            values={**i.values, "start_date": start, "end_date": end})
                shifted.append(i)
            items = shifted
        # 合成规则（照常对平移后的日期判）：时长超过 90 天不建；开始日期早于 today 不建。
        checked = []
        for i in items:
            start, end = date.fromisoformat(i.values["start_date"]), date.fromisoformat(i.values["end_date"])
            if i.buildable and (end - start).days > 90:
                i = replace(i, buildable=False, reason_code="R_DURATION", reason="合成规则：时长超限")
            elif i.buildable and start < today and self.enforce_start:
                i = replace(i, buildable=False, reason_code="R1", reason="R1：开始日期早于今天")
            checked.append(i)
        return Plan(tuple(checked), country=country)

    def create(self, item, approval_url):
        self.calls.append(("create", item.name, approval_url))
        if self.create_result is not None:
            return self.create_result
        self._next += 1
        return Created(f"rec{self._next}")

    def lookup(self, item):
        self.calls.append(("lookup", item.name))
        from qianshu.approval.ports import NotFound
        return self.lookup_result or NotFound()

    def readback(self, record_id, item):
        self.calls.append(("readback", record_id))
        return self.readback_result

    def delete_test(self, record_id, ledger_name):
        self.calls.append(("delete", record_id, ledger_name))
        return self.delete_result

    def compare_existing(self, item):
        self.calls.append(("compare", item.name))
        if self.compare_result is not None:
            return self.compare_result
        if item.name in self.existing_names:
            return Comparison("rec-other", (FieldComparison("gift_days", "same", 3, 3),),
                              existing_name=self.existing_names[item.name])
        if not item.duplicate:
            from qianshu.approval.ports import NotFound
            return NotFound()
        return Comparison("rec-existing", (FieldComparison("gift_days", "same", 3, 3),
                                           FieldComparison("user_tags", "different", ["a"], ["b"])),
                          existing_name=item.name)

    def count(self, kind):
        return sum(1 for call in self.calls if call[0] == kind)


class FakeArchive:
    def __init__(self) -> None:
        self.calls = []
        self.result = Link("https://docs.example.invalid/archive")

    def publish(self, batch, test):
        self.calls.append((batch.application_id, test))
        return self.result


class FakeReporter:
    def __init__(self) -> None:
        self.events = []

    def report(self, event):
        self.events.append(event)

    def of(self, kind):
        return [e for e in self.events if isinstance(e, kind)]


class Clock:
    def __init__(self, now=T0 + timedelta(hours=1)):
        self.value = now

    def __call__(self):
        return self.value


@dataclass
class World:
    tmp: Path
    mode: str = "live"
    targets: tuple = ()
    live_since: datetime | None = T0 - timedelta(days=1)
    daily_parse_limit: int = 30
    replay_days: int = 365
    replay_limit: int = 100
    drill_preface: str = ""

    def __post_init__(self):
        self.mail = FakeMail()
        self.parser = FakeParser()
        self.mingdao = FakeMingdao()
        self.archive = FakeArchive()
        self.reporter = FakeReporter()
        self.clock = Clock()
        self.ledger = Ledger(self.tmp / "state.sqlite3")

    @property
    def settings(self):
        return ApprovalSettings(
            mode=self.mode, owner_address=OWNER, targets=tuple(self.targets), live_since=self.live_since,
            daily_parse_limit=self.daily_parse_limit, state_path=self.tmp / "state.sqlite3",
            replay_days=self.replay_days, replay_limit=self.replay_limit, drill_dir=self.tmp / "drill",
            **({"drill_preface": self.drill_preface} if self.drill_preface else {}))

    def engine(self, **kw) -> Engine:
        return Engine(self.settings, self.ledger, open_mail=self.mail.open, parser=self.parser,
                      mingdao=self.mingdao, archive=self.archive, reporter=self.reporter,
                      now=self.clock, **kw)

    def run(self, times=1):
        engine = self.engine()
        for _ in range(times):
            engine.run_once()
        return engine

    def restart(self):
        self.ledger.close()
        self.ledger = Ledger(self.tmp / "state.sqlite3")


# ---------- 0.6.2（G640）：163 怪癖替身，IMAP 连接层 ----------

def quirk_fields(raw: bytes) -> bytes:
    """163 对 HEADER.FIELDS 的实测响应形状：不返回 Date；From 改写成 ENVELOPE 地址结构；其余字段原样。"""
    out = []
    for line in raw.decode().split("\r\n"):
        name, _, value = line.partition(": ")
        if name.lower() == "date" or not line:
            continue
        if name.lower() == "from":
            address = value[value.index("<") + 1:value.index(">")]
            user, _, domain = address.partition("@")
            line = f'From: (("=?utf-8?B?5ZCI5oiQ?=" NIL "{user}" "{domain}"))'
        elif name.lower() == "message-id":
            line = "MESSAGE-ID: " + value
        out.append(line)
    return ("\r\n".join(out) + "\r\n\r\n").encode()


class QuirkImap:
    """模拟 163 的只读 IMAP 连接（合成数据）：对 HEADER.FIELDS 返回改写过的 From 且不带 Date，
    对 HEADER 返回正常头部。full_header_broken=True 时连 HEADER 也按怪癖返回（模拟日后再变，用于静默失败检测）。"""

    FOLDERS = {"Sent": "sent", "INBOX": "inbox"}

    def __init__(self, mail: FakeMail, *, full_header_broken: bool = False) -> None:
        self.mail = mail
        self.full_header_broken = full_header_broken
        self.selected = None
        self.queries: list[str] = []

    def _box(self):
        return self.mail.folders[self.selected]

    def list(self):
        return "OK", [b'(\\HasNoChildren \\Sent) "/" "Sent"', b'(\\HasNoChildren) "/" "INBOX"']

    def select(self, name, readonly=False):
        assert readonly is True
        self.selected = self.FOLDERS[name.strip('"')]
        return "OK", [str(len(self._box().messages)).encode()]

    def response(self, key):
        box = self._box()
        return key, [str(box.uidvalidity if key == "UIDVALIDITY" else box.uidnext).encode()]

    def uid(self, command, span, query):
        assert command == "FETCH" and "PEEK" in query or query == "(UID)"
        self.queries.append(query)
        box = self._box()
        first, _, last = span.partition(":")
        uids = [u for u in sorted(box.messages) if u >= int(first) and (last == "*" or u <= int(last))]
        if query == "(UID)":
            return "OK", [f"{n} (UID {u})".encode() for n, u in enumerate(uids, 1)]
        section = query[query.index("[") + 1:query.rindex("]")]
        data = []
        for n, u in enumerate(uids, 1):
            raw = box.messages[u][0]
            if section != "HEADER" or self.full_header_broken:
                raw = quirk_fields(raw)
            data += [(f"{n} (UID {u} BODY[{section}] {{{len(raw)}}}".encode(), raw), b")"]
        return "OK", data


def quirk_reader(mail: FakeMail, conn: QuirkImap):
    """头部走真实 ImapMailReader + ReadOnlyMailbox + 怪癖连接；正文与附件仍由 FakeMail 合成。"""
    from qianshu.approval.mailbox import ImapMailReader
    from qianshu.mail.imap import ReadOnlyMailbox

    class _Reader(ImapMailReader):
        def body_parts(self, folder, uidvalidity, uid):
            return mail.body_parts(folder, uidvalidity, uid)

        def attachments(self, folder, uidvalidity, uid):
            return mail.attachments(folder, uidvalidity, uid)

    @contextmanager
    def open_mail():
        yield _Reader(ReadOnlyMailbox(conn), {})

    return open_mail
