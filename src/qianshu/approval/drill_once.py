"""080 一次性只读演练入口（Trace #259 S-1-2）。

    python -m qianshu.approval drill-once --approval <演练档位文件> --env-file <业务私有配置> \\
        --mingdao-config <明道云私有配置> --state <台账副本> --out <输出目录> \\
        --until <水位 ISO 时刻> --samples <样本上限> --budget-usd <费用上限> [--first <N>]

复用演练档全链（判同意 → 对上申请 → 解析 → 模型补全 → 建单门禁 → 同名与同标签查重 → 照抄兜底），到「建单前」为止：

- 档位强制 dryrun；拒绝正式档位文件 `.private/approval-060.env`（G720）与正式台账 `.private/approval-060.sqlite3`
  （及同目录 wal / shm），台账只用副本或临时库。
- 只取发送时刻 ≤ 水位的同意回复；按回复发送时刻取最近 `--samples` 封申请；`--first` 只跑其中最新的 N 封（试通）。
- 外部写全部收住：群汇报换成只落文件的预览（Reporter 的遮盖与出口比对照旧，写到 `<输出目录>/group-preview.md`）；
  存档换成一碰就抛错的桩；明道云只放行只读方法（建单、回读、删除一律抛错并计数）；邮箱读取器只暴露只读方法。
- 模型用量：解析与补全逐次累计 input / output tokens，按单价折算美元，逐封写进 json；累计达 `--budget-usd` 即停
  （每封开跑前判定，单封跑到一半不会中断），汇总写「停止于第 k 封」。只计数，不打印提示词或原文。
- 串行：循环 `Engine.run_once` 直到演练汇总落台账（或达到轮数上限），不用 `run_forever`。

输出（目录权限 0700，文件 0600）：逐封 `<指纹前 16 位>.json` / `.md`、演练档原有的 `summary.json`，以及本入口的
`drill-once-summary.json`（样本数、会建条目数与可建率、补全字段分布、转人工原因按 `reason_category` 分布、累计用量、
写入调用计数）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

from ..config import ApprovalSettings, ConfigError
from .drill import SUMMARY_NOTICE, DrillOptions, _write, fingerprint
from .ports import CATEGORIES, Built, NotBuilt, reason_category

# 单价（美元 / 百万 token）：docs/验证与门禁.md「按 Trace §5 的 Sonnet 参考单价计费，即时每百万输入 / 输出 2 / 10 美元」
# （同 docs/traces/157-050试运行上线/合同.md 的 Sonnet 5.5 官方单价）。解析与补全默认模型均为 claude-sonnet-5-5；
# 换模型或换价时用 --price-input / --price-output 覆盖，汇总里写明所用单价。
PRICE_INPUT_PER_MTOK = 2.0
PRICE_OUTPUT_PER_MTOK = 10.0

OFFICIAL_ENV_NAME = "approval-060.env"
OFFICIAL_STATE_NAME = "approval-060.sqlite3"
OFFICIAL_STATE_NAMES = (OFFICIAL_STATE_NAME, f"{OFFICIAL_STATE_NAME}-wal", f"{OFFICIAL_STATE_NAME}-shm")
SQLITE_SIDE_SUFFIXES = ("-wal", "-shm", "-journal")
PREVIEW_FILE = "group-preview.md"
SUMMARY_FILE = "drill-once-summary.json"
SUMMARY_SCHEMA = "qianshu.drill-once.v1"
REPLAY_CAP = 100000          # 演练档自身的回放上限放到最大，样本数只由 --samples / --first 管
WINDOW_DAYS = 3660           # 水位之前的回看窗口（config 允许的上限）
MAX_ROUNDS = 6
ROUND_PAUSE_SECONDS = 60
PREVIEW_RECORD_ID = "演练未建"
PARSED = ("parsed", "done")  # 逐封 json 写出时出了条目的状态记 parsed（drill._replay_one），台账里记 done
WRITE_KEYS = ("mingdao_create", "mingdao_readback", "mingdao_delete", "archive_publish", "group_send", "mail_write")

_ROOT = Path(__file__).resolve().parents[3]


class DrillRefused(ValueError):
    """演练入口拒绝启动（路径或参数不合规），不连任何外部系统。"""


class WriteBlocked(RuntimeError):
    """演练里碰到了写接口。"""


# ---------------------------------------------------------------- 路径核对

def _main_checkouts() -> list[Path]:
    """本代码所在检出，以及（若是 git 工作树）对应的主检出。"""
    roots = [_ROOT]
    marker = _ROOT / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                gitdir = Path(text.removeprefix("gitdir:").strip())
                # <主检出>/.git/worktrees/<名>
                if gitdir.parent.name == "worktrees":
                    roots.append(gitdir.parents[2])
    except OSError:
        pass
    return roots


def _same(path: Path, other: Path) -> bool:
    try:
        return other.exists() and path.exists() and path.samefile(other)
    except OSError:
        return False


def check_paths(approval: Path, state: Path, *, roots: list[Path] | None = None) -> None:
    """G720：演练不得读正式档位文件；台账不得是正式台账（含同目录 wal / shm）。按解析后的真实路径判断。"""
    roots = _main_checkouts() if roots is None else roots
    real = approval.resolve()
    if real.name == OFFICIAL_ENV_NAME or any(_same(real, root / ".private" / OFFICIAL_ENV_NAME) for root in roots):
        raise DrillRefused("演练不得读取正式档位文件 approval-060.env（G720），请另备演练专用档位文件。")
    real = state.resolve()
    if real.name.endswith(SQLITE_SIDE_SUFFIXES):
        raise DrillRefused("--state 须指向台账副本的主文件，不能是 wal / shm / journal。")
    if (real.name in OFFICIAL_STATE_NAMES and real.parent.name == ".private") or any(
            _same(real, root / ".private" / name) for root in roots for name in OFFICIAL_STATE_NAMES):
        raise DrillRefused("--state 指向正式台账，演练只用台账副本或临时库。")


def read_owner(approval: Path) -> tuple[str, list[str]]:
    """演练档位文件只取产品负责人发件地址；档位强制 dryrun，其余 QIANSHU_APPROVAL_* 键忽略（返回提示）。"""
    from ..config import _ADDRESS_SHAPE, _read_private_values

    if not approval.is_file():
        raise DrillRefused("演练档位文件不存在。")
    values = _read_private_values(approval)
    owner = (values.get("QIANSHU_APPROVAL_OWNER_ADDRESS") or "").strip()
    if not _ADDRESS_SHAPE.fullmatch(owner):
        raise DrillRefused("演练档位文件须有有效的 QIANSHU_APPROVAL_OWNER_ADDRESS。")
    notes = []
    mode = (values.get("QIANSHU_APPROVAL_MODE") or "").strip()
    if mode and mode != "dryrun":
        notes.append(f"档位文件写的是 {mode}，演练入口一律按 dryrun 运行。")
    ignored = sorted(k for k in values if k.startswith("QIANSHU_APPROVAL_")
                     and k not in ("QIANSHU_APPROVAL_OWNER_ADDRESS", "QIANSHU_APPROVAL_MODE"))
    if ignored:
        notes.append(f"档位文件中以下键由命令参数取代，已忽略：{'、'.join(ignored)}")
    return owner, notes


def parse_until(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise DrillRefused("--until 须为带时区的 ISO 时刻。") from None
    if value.tzinfo is None:
        raise DrillRefused("--until 须为带时区的 ISO 时刻。")
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------- 用量与写入计数

class UsageMeter:
    """逐次累计模型用量。add(kind, input_tokens, output_tokens)；kind 为 parse / fill。只存计数。"""

    def __init__(self, price_input: float = PRICE_INPUT_PER_MTOK, price_output: float = PRICE_OUTPUT_PER_MTOK) -> None:
        self.price_input = price_input
        self.price_output = price_output
        self.calls: Counter = Counter()
        self.input_tokens = 0
        self.output_tokens = 0

    def add(self, kind: str, input_tokens: int, output_tokens: int) -> None:
        self.calls[kind] += 1
        self.input_tokens += max(int(input_tokens or 0), 0)
        self.output_tokens += max(int(output_tokens or 0), 0)

    @property
    def usd(self) -> float:
        return (self.input_tokens * self.price_input + self.output_tokens * self.price_output) / 1_000_000

    def snapshot(self) -> dict[str, Any]:
        return {"calls": dict(self.calls), "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "usd": round(self.usd, 4)}

    @staticmethod
    def delta(after: Mapping[str, Any], before: Mapping[str, Any]) -> dict[str, Any]:
        calls = Counter(after["calls"])
        calls.subtract(before["calls"])
        return {"calls": {k: v for k, v in calls.items() if v}, "input_tokens": after["input_tokens"] - before["input_tokens"],
                "output_tokens": after["output_tokens"] - before["output_tokens"],
                "usd": round(after["usd"] - before["usd"], 4)}


def budget_halt(meter: UsageMeter, budget_usd: float) -> Callable[[], str | None]:
    def halt() -> str | None:
        if meter.usd >= budget_usd:
            return f"累计估算费用 {meter.usd:.4f} 美元已达上限 {budget_usd:.4f} 美元"
        return None
    return halt


def metered_fill_call(config: Mapping[str, str], *, on_usage: Callable[[str, int, int], None]) -> Callable[[str, str], str]:
    """与 fill.anthropic_call 同参数（主用密钥、端点、模型、max_tokens=4096）的补全调用，另把 usage 交给 on_usage。
    fill.py 不在 080 S-1-2 的改动范围内，故在此复刻；一致性由 tests/approval/test_080_drill_once.py 对照。"""
    from ..ai.anthropic import trial_client
    from ..parse.model import DEFAULT_MODEL

    api_key = config.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("缺少 ANTHROPIC_API_KEY")
    base_url = config.get("ANTHROPIC_BASE_URL")
    model = config.get("ANTHROPIC_MODEL", DEFAULT_MODEL)

    def call(system: str, user: str) -> str:
        with trial_client(api_key=api_key, base_url=base_url) as client:
            reply = client.messages.create(model=model, max_tokens=4096, system=system,
                                           messages=[{"role": "user", "content": user}])
        usage = getattr(reply, "usage", None)
        on_usage("fill", getattr(usage, "input_tokens", 0) or 0, getattr(usage, "output_tokens", 0) or 0)
        return "".join(getattr(block, "text", "") for block in getattr(reply, "content", ())
                       if getattr(block, "type", None) == "text")

    return call


# ---------------------------------------------------------------- 外部写收口

class ReadOnlyMingdao:
    """明道云端口只放行只读方法；建单、回读、删除一律计数后抛 WriteBlocked。"""

    READS = frozenset({"ready", "plan", "compare_existing", "history", "history_packages", "lookup"})
    WRITES = {"create": "mingdao_create", "readback": "mingdao_readback", "delete_test": "mingdao_delete"}

    def __init__(self, inner: Any, writes: Counter) -> None:
        self._inner = inner
        self._writes = writes

    def __getattr__(self, name: str) -> Any:
        if name in self.READS:
            return getattr(self._inner, name)
        if name in self.WRITES:
            key = self.WRITES[name]

            def blocked(*args: Any, **kwargs: Any) -> Any:
                self._writes[key] += 1
                raise WriteBlocked(f"演练不得调用明道云 {name}")
            return blocked
        raise AttributeError(name)


class RefusingArchive:
    """存档桩：一碰就计数并抛错。sensitive 供 service.refresh_outlets 更新出口比对登记。"""

    def __init__(self, writes: Counter) -> None:
        self.writes = writes
        self.sensitive: tuple[str, ...] = ()

    def publish(self, batch: Any, test: bool) -> Any:
        self.writes["archive_publish"] += 1
        raise WriteBlocked("演练不得写存档")


class ReadOnlyReader:
    """邮箱读取器只暴露 MailReader 的只读方法（底层本就是 EXAMINE + BODY.PEEK）。"""

    METHODS = frozenset({"status", "uids", "headers", "body_parts", "attachments"})

    def __init__(self, inner: Any, writes: Counter) -> None:
        self._inner = inner
        self._writes = writes

    @property
    def commands(self) -> Any:
        return getattr(self._inner, "commands", None)

    def __getattr__(self, name: str) -> Any:
        if name in self.METHODS:
            return getattr(self._inner, name)
        self._writes["mail_write"] += 1
        raise WriteBlocked(f"演练的邮箱读取器不提供 {name}")


class PreviewAnnounce:
    """取代飞书群发送：Reporter 遮盖、出口比对之后的文本只追加到预览文件，不发出。"""

    def __init__(self, path: Path, writes: Counter) -> None:
        self.path = path
        self.writes = writes
        self.count = 0
        self.label = ""

    def __call__(self, text: str) -> None:
        self.count += 1
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        new = not self.path.exists()
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(f"## {self.label or '运行提示'}（预览第 {self.count} 条，未发出）\n\n{text}\n\n")
        if new:
            self.path.chmod(0o600)


def seal(engine: Any, writes: Counter) -> None:
    """把装配好的 Engine 的明道云、存档、邮箱出口换成只读 / 抛错版本。群汇报出口在装配时注入（见 service.build_engine）。"""
    engine.mingdao = ReadOnlyMingdao(engine.mingdao, writes)
    engine.archive = RefusingArchive(writes)
    opener = engine.open_mail

    @contextmanager
    def open_mail():
        with opener() as reader:
            yield ReadOnlyReader(reader, writes)

    engine.open_mail = open_mail


# ---------------------------------------------------------------- 逐封记录

def _fill_label(line: str) -> str | None:
    """补全项的「字段名：值（依据：…）」行取字段名；不是补全项返回 None。"""
    if "（依据：" not in line or "：" not in line:
        return None
    return line.split("：", 1)[0].strip() or None


class Recorder:
    """DrillOptions 的 start / enrich 钩子：逐封用量、写入计数、转人工归类、补全字段与群汇报预览。"""

    def __init__(self, engine: Any, meter: UsageMeter, writes: Counter, preview: PreviewAnnounce | None) -> None:
        self.engine = engine
        self.meter = meter
        self.writes = writes
        self.preview = preview
        self.app_id: str | None = None
        self.usage_before = meter.snapshot()
        self.writes_before: Counter = Counter()

    def start(self, app_id: str) -> None:
        self.app_id = app_id
        self.usage_before = self.meter.snapshot()
        self.writes_before = Counter(self.writes)
        if self.preview is not None:
            self.preview.label = fingerprint(app_id)[:16]

    def enrich(self, record: dict, reply: Mapping[str, Any]) -> None:
        record["usage"] = UsageMeter.delta(self.meter.snapshot(), self.usage_before)
        manual = []
        if record["status"] not in PARSED:
            manual.append({"key": None, "name": "整封", "category": reason_category(record.get("failure")),
                           "reason": record.get("failure")})
        for entry in record["items"]:
            if not entry["buildable"]:
                manual.append({"key": entry["key"], "name": entry["name"],
                               "category": entry.get("category") or reason_category(entry["reason_code"], entry["reason"]),
                               "reason": entry["reason"] or entry["reason_code"]})
        record["would_build"] = [{"key": e["key"], "name": e["name"], "values": e["values"],
                                  "adjustments": e["adjustments"]} for e in record["items"] if e["buildable"]]
        record["fills"] = [line for e in record["items"] for line in e["adjustments"] if _fill_label(line)]
        record["manual"] = manual
        record["manual_by_category"] = dict(Counter(m["category"] for m in manual))
        record["dedupe"] = [{"key": e["key"], "name_check": e["name_check"], "same_tag": e["same_tag"]}
                            for e in record["items"]]
        self._preview(record, reply)
        delta = Counter(self.writes)
        delta.subtract(self.writes_before)
        record["writes"] = {key: delta.get(key, 0) for key in WRITE_KEYS}
        record["group_preview"] = self.preview is not None

    def _preview(self, record: dict, reply: Mapping[str, Any]) -> None:
        """按正式档口径生成本封会发的群汇报（建成 / 未建），经同一 ReportAdapter → Reporter（遮盖、出口比对）落预览文件。
        直接调用汇报端口，不走 Engine.report（不写不建留痕表、不计轮次）。"""
        if self.preview is None or self.app_id is None:
            return
        authored = "\n".join(json.loads(reply["authored_json"] or "[]"))
        reporter = self.engine.reporter
        events: list[Any] = []
        if record["status"] not in PARSED:
            events.append(NotBuilt(reply["reply_id"], self.app_id, (("整封", record.get("failure") or "未解析"),),
                                   authored))
        else:
            for entry in record["items"]:
                if entry["buildable"]:
                    events.append(Built(self.app_id, entry["name"], PREVIEW_RECORD_ID, False, authored,
                                        adjustments=tuple(entry["adjustments"])))
            reasons = tuple((e["name"], e["reason"] or e["reason_code"] or "不满足建单条件")
                            for e in record["items"] if not e["buildable"])
            if reasons:
                events.append(NotBuilt(reply["reply_id"], self.app_id, reasons, authored))
        for event in events:
            try:
                reporter.report(event)
            except Exception as error:
                record.setdefault("preview_errors", []).append(type(error).__name__)
        self.preview.label = ""


# ---------------------------------------------------------------- 运行与汇总

def run_drill(engine: Any, options: DrillOptions, *, max_rounds: int = MAX_ROUNDS,
              wait: Callable[[float], Any] = time.sleep, pause: float = ROUND_PAUSE_SECONDS) -> int:
    """串行循环 run_once，直到演练汇总落台账或达到轮数上限。返回实际轮数。"""
    engine.drill_options = options
    rounds = 0
    while not engine.ledger.has_notice(SUMMARY_NOTICE) and rounds < max_rounds:
        rounds += 1
        engine.run_once()
        if not engine.ledger.has_notice(SUMMARY_NOTICE) and rounds < max_rounds:
            wait(pause)   # 本轮读信失败或索引重建：等一会再试
    return rounds


def summarize(engine: Any, out: Path, meter: UsageMeter, writes: Counter, options: DrillOptions,
              budget_usd: float, rounds: int, preview: PreviewAnnounce | None) -> dict[str, Any]:
    ledger = engine.ledger
    apps = {fingerprint(row["application_id"])[:16]: row for row in ledger.replay_apps()}
    records = []
    for stem in sorted(apps):
        path = out / f"{stem}.json"
        if path.exists():
            records.append(json.loads(path.read_text(encoding="utf-8")))
    items = [entry for record in records for entry in record["items"]]
    buildable = sum(1 for entry in items if entry["buildable"])
    manual = Counter({category: 0 for category in CATEGORIES})
    whole = Counter({category: 0 for category in CATEGORIES})
    for record in records:
        for entry in record.get("manual", ()):
            manual[entry["category"]] += 1
            if entry["key"] is None:
                whole[entry["category"]] += 1
    fills = Counter(_fill_label(line) for record in records for line in record.get("fills", ()))
    same_tag = Counter(entry["same_tag"]["verdict"] for entry in items if entry.get("same_tag"))
    names = [entry["name_check"] for entry in items if entry.get("name_check")]
    drill_summary = {}
    if (out / "summary.json").exists():
        drill_summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    halted = drill_summary.get("halted")
    total_writes = {key: writes.get(key, 0) for key in WRITE_KEYS}
    stats = {
        "schema": SUMMARY_SCHEMA,
        "generated_at": engine.now().isoformat(),
        "complete": ledger.has_notice(SUMMARY_NOTICE),
        "rounds": rounds,
        "sample": {"until": options.until.isoformat() if options.until else None, "newest": options.newest,
                   "first": options.first, "size": (drill_summary.get("sample") or {}).get("size")},
        "applications": {"records": len(records), "status": dict(Counter(r["status"] for r in records))},
        "items": {"total": len(items), "would_build": buildable,
                  "rate": round(buildable / len(items), 4) if items else None},
        "fill_fields": dict(fills),
        # 070 记账第 4 项：转人工原因一律按 reason_category 归类（含整封未出条目的）。
        "manual_by_category": dict(manual),
        "manual_whole_by_category": dict(whole),
        "same_name": {"compared": len(names), "matched": sum(1 for n in names if n["match"])},
        "same_tag": dict(same_tag),
        "usage": {**meter.snapshot(), "price_per_mtok": {"input": meter.price_input, "output": meter.price_output},
                  "budget_usd": budget_usd},
        "halted": halted,
        "writes": total_writes,
        "writes_total": sum(total_writes.values()),
        "group_preview": {"file": PREVIEW_FILE, "messages": preview.count if preview else 0},
    }
    if halted:
        stats["note"] = f"费用达上限，停止于第 {halted['after']} 封"
    _write(out / SUMMARY_FILE, json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    return stats


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m qianshu.approval drill-once",
                                     description="080 一次性只读演练（不发群、不写存档、不建单，台账用副本）。")
    parser.add_argument("--approval", required=True, type=Path, help="演练专用档位文件（只取产品负责人地址）")
    parser.add_argument("--env-file", required=True, type=Path, help="业务私有配置")
    parser.add_argument("--mingdao-config", required=True, type=Path, help="明道云私有配置")
    parser.add_argument("--companies-file", type=Path)
    parser.add_argument("--state", required=True, type=Path, help="台账副本（不得是正式台账）")
    parser.add_argument("--out", required=True, type=Path, help="输出目录")
    parser.add_argument("--until", required=True, help="水位：只取发送时刻 ≤ 此刻的同意回复（带时区 ISO）")
    parser.add_argument("--samples", required=True, type=int, help="样本上限：取最近的若干封申请")
    parser.add_argument("--budget-usd", required=True, type=float, help="费用上限（美元，按单价估算）")
    parser.add_argument("--first", type=int, help="只跑样本里最新的 N 封（试通）")
    parser.add_argument("--price-input", type=float, default=PRICE_INPUT_PER_MTOK, help="输入单价，美元 / 百万 token")
    parser.add_argument("--price-output", type=float, default=PRICE_OUTPUT_PER_MTOK, help="输出单价，美元 / 百万 token")
    parser.add_argument("--max-rounds", type=int, default=MAX_ROUNDS)
    return parser


def main(argv: list[str] | None = None, *, build: Callable[..., tuple[Any, Any]] | None = None,
         wait: Callable[[float], Any] = time.sleep) -> int:
    """一次性命令：退出时撤掉本命令装的日志处理器，还原根日志器原有处理器与级别（不影响同进程其他调用方）。"""
    import logging

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        return _main(argv, build=build, wait=wait)
    finally:
        for handler in list(root.handlers):
            if handler not in handlers:
                root.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
        for handler in handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(level)


def _main(argv: list[str] | None, *, build: Callable[..., tuple[Any, Any]] | None,
          wait: Callable[[float], Any]) -> int:
    from .service import read_business

    parser = _parser()
    args = parser.parse_args(argv)
    for name in ("samples", "max_rounds"):
        if getattr(args, name) < 1:
            parser.error(f"--{name.replace('_', '-')} 须为正整数。")
    if args.first is not None and args.first < 1:
        parser.error("--first 须为正整数。")
    if not args.budget_usd > 0 or args.price_input < 0 or args.price_output < 0:
        parser.error("--budget-usd 须大于 0，单价不得为负。")
    try:
        check_paths(args.approval, args.state)
        owner, notes = read_owner(args.approval)
        until = parse_until(args.until)
        business = read_business(args.env_file)
    except (DrillRefused, ConfigError) as error:
        print(error, file=sys.stderr)
        return 2
    for note in notes:
        print(note, file=sys.stderr)
    if not args.state.exists():
        print("台账副本不存在：将新建临时库，首轮会只读拉取邮箱头部索引。", file=sys.stderr)
    args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = ApprovalSettings(mode="dryrun", owner_address=owner, state_path=args.state, replay_days=WINDOW_DAYS,
                                replay_limit=REPLAY_CAP, drill_dir=args.out)
    meter = UsageMeter(args.price_input, args.price_output)
    writes: Counter = Counter({key: 0 for key in WRITE_KEYS})
    preview = PreviewAnnounce(args.out / PREVIEW_FILE, writes)
    from ..logs import setup_logging

    setup_logging(business)
    business["__env_file__"] = str(args.env_file)
    if build is None:
        from .service import build_engine as build
    try:
        engine, ledger = build(settings, business, args.mingdao_config, companies_file=args.companies_file,
                               announce=preview, archive=RefusingArchive(writes), on_model_usage=meter.add,
                               fill_call=partial(metered_fill_call, on_usage=meter.add))
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception as error:
        print(f"演练装配失败（{type(error).__name__}），请核对私有配置。", file=sys.stderr)
        return 1
    try:
        announce = getattr(getattr(engine.reporter, "reporter", None), "announce", None)
        if announce is not preview:
            print("群汇报出口未换成预览文件，拒绝运行。", file=sys.stderr)
            return 2
        if ledger.has_notice(SUMMARY_NOTICE):
            print("台账副本已有演练汇总标记（drill-summary）：这份副本上已跑完过一次演练。请换一份新副本，或对副本执行 "
                  "python -m qianshu.approval reset-replay --state <副本> --note <说明> 后再跑。", file=sys.stderr)
            return 2
        seal(engine, writes)
        recorder = Recorder(engine, meter, writes, preview)
        options = DrillOptions(until=until, newest=args.samples, first=args.first,
                               halt=budget_halt(meter, args.budget_usd), start=recorder.start, enrich=recorder.enrich)
        failure = None
        rounds = 0
        try:
            rounds = run_drill(engine, options, max_rounds=args.max_rounds, wait=wait)
        except Exception as error:   # 只报异常类型，不带内容；已跑完的逐封记录与台账副本保留，可续跑
            failure = type(error).__name__
            print(f"演练中途异常（{failure}），已停；汇总照写。", file=sys.stderr)
        stats = summarize(engine, args.out, meter, writes, options, args.budget_usd, rounds, preview)
    finally:
        ledger.close()
    print(f"演练{'完成' if stats['complete'] else '未完成（达到轮数上限）'}：逐封记录 {stats['applications']['records']} 封，"
          f"条目 {stats['items']['total']}，会建 {stats['items']['would_build']}；模型调用 {sum(meter.calls.values())} 次，"
          f"估算 {meter.usd:.4f} 美元；写入调用 {stats['writes_total']}。")
    if stats.get("note"):
        print(stats["note"])
    return 0 if failure is None and stats["complete"] and stats["writes_total"] == 0 else 1
