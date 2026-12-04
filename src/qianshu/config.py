"""从指定的 .env 文件读取外部依赖配置。"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from dotenv import dotenv_values
from dotenv.parser import parse_stream

CONFIG_KEYS = (
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
    "FEISHU_CHAT_ID",
    "FEISHU_WIKI_CHECK_NODE",
    "MINGDAO_ACCOUNT",
    "MINGDAO_PASSWORD",
    "MINGDAO_BASE_URL",
    "MINGDAO_APP_ID",
    "MINGDAO_PROJECT_ID",
    "MINGDAO_WORKSHEET_ID",
    "MINGDAO_VIEW_ID",
    "MINGDAO_SUBMIT_BTN_ID",
    "MAIL_HOST",
    "MAIL_PORT",
    "MAIL_USER",
    "MAIL_PASSWORD",
    "MAIL_FOLDER",
    "AI_PLATFORM",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "AI_ACTIVE_PROFILE",
    "AI_BACKUP_PLATFORM",
    "AI_BACKUP_MODEL",
    "AI_BACKUP_BASE_URL",
    "AI_BACKUP_API_KEY",
    "FEISHU_ARCHIVE_TARGETED_SUMMARY_URL",
    "FEISHU_ARCHIVE_PUBLIC_SUMMARY_URL",
    "FEISHU_ARCHIVE_LINK_SHARE_ENTITY",
    "PACKAGE_PINS_FILE",
)

# 端口、邮箱文件夹名和模型名仅用于选择连接端口、收件范围和模型，允许写入日志。
# 其余配置默认脱敏，包括以后新增的配置项。
LOGGABLE_CONFIG_KEYS = frozenset({
    "MAIL_PORT",
    "MAIL_FOLDER",
    "ANTHROPIC_MODEL",
})
REDACTED = "[已脱敏]"


def registered_credentials(values, official_keys=()):
    """#57 展示与出口共同登记所有非空私有配置，官方鉴权键始终纳入。"""
    display = LOGGABLE_CONFIG_KEYS | {"FEISHU_CALLBACK_MAX_AGE_SECONDS"}
    return {key: value for key, value in values.items()
            if isinstance(value, str) and value.strip() and (key not in display or key in official_keys)}


class ConfigError(ValueError):
    """配置文件不可读，或调用方所需的配置缺失。"""


class Config(Mapping[str, str]):
    """按键读取配置，文本表示只展示已填的键名。"""

    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def __getitem__(self, key: str) -> str:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        keys = ", ".join(
            key if key in LOGGABLE_CONFIG_KEYS else f"{key}={REDACTED}" for key in self
        )
        return f"Config({keys})"


def load_config(*required: str, env_file: Path = Path(".env")) -> Config:
    """读取已填写的配置，按调用方传入的键校验必填项。"""
    try:
        with env_file.open(encoding="utf-8-sig") as stream:
            raw_values = dotenv_values(stream=stream, interpolate=False)
    except FileNotFoundError:
        raw_values = {}
    except (OSError, UnicodeError):
        raise ConfigError("无法读取 .env 配置文件，请检查文件权限和 UTF-8 编码。") from None

    config = {}
    for key in CONFIG_KEYS:
        value = raw_values.get(key)
        if value and value.strip():
            config[key] = value

    missing = [key for key in required if key not in config]
    if missing:
        raise ConfigError(f"缺少配置，请在 .env 中填写：{'、'.join(missing)}")
    return Config(config)


def trial_config(path: Path, *, approval=False) -> Config:
    """从显式私有文件读取试运行开关，业务配置只在收信开启后读取。"""
    try:
        with path.open(encoding="utf-8-sig") as stream:
            values = {}
            for binding in parse_stream(stream):
                if binding.error or (binding.key and binding.key.startswith("MAIL_TRIAL_") and binding.key in values):
                    raise ConfigError("试运行开关文件有重复键或格式不明。")
                if binding.key is not None:
                    values[binding.key] = binding.value
    except (OSError, UnicodeError):
        raise ConfigError("无法读取试运行私有开关。") from None
    result = {}
    for name in ("RECEIVE", "CARD"):
        key = f"MAIL_TRIAL_{name}_ENABLED"
        value = values.get(key, "false")
        if value not in {"true", "false"}:
            raise ConfigError("试运行开关须为 true 或 false。")
        result[key] = value
    if result["MAIL_TRIAL_CARD_ENABLED"] == "true" and result["MAIL_TRIAL_RECEIVE_ENABLED"] != "true":
        raise ConfigError("出卡须先开启收信。")
    if approval:
        _approval_switches(values, result)
    limit = values.get("MAIL_TRIAL_DAILY_PARSE_LIMIT", "15")
    if not limit or not limit.isascii() or not limit.isdecimal() or len(limit) > 9:
        raise ConfigError("试运行每日解析上限须为非负整数。")
    if values.get("MAIL_TRIAL_TRIAGE_MODEL", "claude-haiku-5-5") != "claude-haiku-5-5":
        raise ConfigError("试运行分拣模型与登记不符。")
    result["MAIL_TRIAL_DAILY_PARSE_LIMIT"] = limit
    return Config(result)


class TrialModeProbe:
    """监听普通配置加载期间异步读取初始档位。SDK 线程只读取已发布的结果。"""

    def __init__(self, path):
        import _thread
        from threading import Event

        self.done = Event()
        self.values = None
        try:
            _thread.start_new_thread(self._read, (path,))
        except RuntimeError:
            self.done.set()

    def _read(self, path):
        try:
            self.values = trial_config(path)
        except Exception:
            pass
        finally:
            self.done.set()


def _approval_switches(values, result):
    window_key = "MAIL_TRIAL_MEMBER_CHECK_SECONDS"
    window = values.get(window_key, "120")
    if not isinstance(window, str) or not re.fullmatch(r"[1-9][0-9]{0,2}", window) or int(window) > 120:
        raise ConfigError("点击成员核验时限须为 1 至 120 秒。")
    result[window_key] = window
    create = values.get("MAIL_TRIAL_CREATE_ENABLED", "false")
    country = values.get("MAIL_TRIAL_CREATE_COUNTRY", "")
    members = values.get("MAIL_TRIAL_APPROVER_OPEN_IDS", "")
    if (create not in {"true", "false"} or country is None or members is None
            or (country and (country != country.strip() or not re.fullmatch(r"\w[\w -]{0,79}", country)))
            or (members and len(set(members.split(","))) != len(members.split(",")))
            or (members and not re.fullmatch(r"ou_[A-Za-z0-9]+(?:,ou_[A-Za-z0-9]+)*", members))
            or (create == "true" and (result["MAIL_TRIAL_CARD_ENABLED"] != "true" or not country or not members))):
        raise ConfigError("试运行建单配置缺失或格式无效。")
    for key in ("MAIL_TRIAL_CREATE_ENABLED", "MAIL_TRIAL_CREATE_COUNTRY", "MAIL_TRIAL_APPROVER_OPEN_IDS"):
        if key in values:
            result[key] = values[key]
    # 守望者登记的存档发布确认（X8a 合成试写 / X8b 首次真实发布）。未登记即不发布。
    purpose = values.get("MAIL_TRIAL_ARCHIVE_PURPOSE", "")
    if purpose not in {"", "X8a", "X8b"}:
        raise ConfigError("试运行存档发布确认须为 X8a 或 X8b。")
    if purpose:
        result["MAIL_TRIAL_ARCHIVE_PURPOSE"] = purpose
    # 建单官方回读等待上限（秒，2d）。未登记按 120 秒。
    readback = values.get("MAIL_TRIAL_READBACK_SECONDS")
    if readback is not None:
        if not re.fullmatch(r"[1-9][0-9]{0,2}", readback or "") or int(readback) > 600:
            raise ConfigError("建单回读等待上限须为 1 至 600 秒。")
        result["MAIL_TRIAL_READBACK_SECONDS"] = readback


# ---- 060 已发送同意建单（Trace #221）：私有档位文件 ----

APPROVAL_MODES = ("off", "dryrun", "test", "live")
_APPROVAL_PREFIX = "QIANSHU_APPROVAL_"
_APPROVAL_KEYS = frozenset({
    "QIANSHU_APPROVAL_MODE",
    "QIANSHU_APPROVAL_OWNER_ADDRESS",
    "QIANSHU_APPROVAL_TARGETS",
    "QIANSHU_APPROVAL_LIVE_SINCE",
    "QIANSHU_APPROVAL_DAILY_PARSE_LIMIT",
    "QIANSHU_APPROVAL_STATE_PATH",
    "QIANSHU_APPROVAL_REPLAY_DAYS",
    "QIANSHU_APPROVAL_REPLAY_LIMIT",
    "QIANSHU_APPROVAL_DRILL_DIR",
    "QIANSHU_APPROVAL_DRILL_PREFACE",
})
_MESSAGE_ID_SHAPE = re.compile(r"<[!-;=?-~]+>")
_ADDRESS_SHAPE = re.compile(r"[^\s@<>\"]+@[^\s@<>\"]+\.[^\s@<>\"]+")


@dataclass(frozen=True, repr=False)
class ApprovalSettings:
    """060 档位与主路参数。repr 不展示地址与 Message-ID。"""

    mode: str
    owner_address: str = ""
    targets: tuple[str, ...] = ()
    live_since: datetime | None = None
    daily_parse_limit: int = 30
    state_path: Path | None = None
    replay_days: int = 365
    replay_limit: int = 100
    drill_dir: Path | None = None
    drill_preface: str = ""  # 演练汇总第一行（部署时的作废说明等），由档位私有文件给出，不写死

    def __repr__(self) -> str:
        return (f"ApprovalSettings(mode={self.mode}, targets={len(self.targets)}, "
                f"daily_parse_limit={self.daily_parse_limit}, replay_days={self.replay_days}, "
                f"replay_limit={self.replay_limit})")


def _read_private_values(path: Path) -> dict[str, str | None]:
    try:
        with path.open(encoding="utf-8-sig") as stream:
            values: dict[str, str | None] = {}
            for binding in parse_stream(stream):
                if binding.error:
                    raise ConfigError("档位私有文件格式不明。")
                if binding.key is None:
                    continue
                if binding.key in values and (binding.key.startswith(_APPROVAL_PREFIX)
                                              or binding.key.startswith("MAIL_TRIAL_")):
                    raise ConfigError("档位私有文件有重复键。")
                values[binding.key] = binding.value
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ConfigError("无法读取档位私有文件。") from None
    return values


def _trial_switch_on(values: Mapping[str, str | None]) -> bool:
    return any(key.startswith("MAIL_TRIAL_") and key.endswith("_ENABLED")
               and (value or "").strip().lower() != "false" and (value or "").strip() != ""
               for key, value in values.items())


def _positive(values, key, default, *, upper):
    raw = values.get(key)
    if raw is None or raw == "":
        return default
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 9 or not 1 <= int(raw) <= upper:
        raise ConfigError(f"{key} 须为 1 至 {upper} 的整数。")
    return int(raw)


def approval_config(path: Path, *, trial_path: Path | None = None) -> ApprovalSettings:
    """读取 060 档位私有文件。

    档位不为 off 时，若本文件或 050 试运行开关文件（trial_path）里任一 MAIL_TRIAL_*_ENABLED
    为开，拒绝启动，避免新旧两条路径同时处理同一收信邮箱。
    """
    values = _read_private_values(path)
    unknown = sorted(key for key in values if key.startswith(_APPROVAL_PREFIX) and key not in _APPROVAL_KEYS)
    if unknown:
        raise ConfigError(f"档位私有文件含未知键：{'、'.join(unknown)}")
    mode = (values.get("QIANSHU_APPROVAL_MODE") or "off").strip()
    if mode not in APPROVAL_MODES:
        raise ConfigError("QIANSHU_APPROVAL_MODE 须为 off、dryrun、test 或 live。")
    if mode == "off":
        return ApprovalSettings(mode="off")
    trial_values = dict(values)
    if trial_path is not None:
        trial_values.update(_read_private_values(trial_path))
    if _trial_switch_on(trial_values):
        raise ConfigError("050 试运行开关（MAIL_TRIAL_*_ENABLED）仍为开，060 档位不能同时启用。")

    owner = (values.get("QIANSHU_APPROVAL_OWNER_ADDRESS") or "").strip()
    if not _ADDRESS_SHAPE.fullmatch(owner):
        raise ConfigError("请配置有效的 QIANSHU_APPROVAL_OWNER_ADDRESS。")
    raw_targets = [item.strip() for item in (values.get("QIANSHU_APPROVAL_TARGETS") or "").split(",") if item.strip()]
    if any(not _MESSAGE_ID_SHAPE.fullmatch(item) for item in raw_targets) or len(set(raw_targets)) != len(raw_targets):
        raise ConfigError("QIANSHU_APPROVAL_TARGETS 须为逗号分隔、不重复的 <Message-ID>。")
    state = (values.get("QIANSHU_APPROVAL_STATE_PATH") or "").strip()
    if not state:
        raise ConfigError("请配置 QIANSHU_APPROVAL_STATE_PATH。")
    live_since = None
    raw_since = (values.get("QIANSHU_APPROVAL_LIVE_SINCE") or "").strip()
    if raw_since:
        try:
            live_since = datetime.fromisoformat(raw_since.replace("Z", "+00:00"))
        except ValueError:
            raise ConfigError("QIANSHU_APPROVAL_LIVE_SINCE 须为带时区的 ISO 时刻。") from None
        if live_since.tzinfo is None:
            raise ConfigError("QIANSHU_APPROVAL_LIVE_SINCE 须为带时区的 ISO 时刻。")
        live_since = live_since.astimezone(timezone.utc)
    if mode == "live" and live_since is None:
        raise ConfigError("正式档须配置 QIANSHU_APPROVAL_LIVE_SINCE（水位）。")
    if mode == "test" and not raw_targets:
        raise ConfigError("测试档须登记 QIANSHU_APPROVAL_TARGETS。")
    drill = (values.get("QIANSHU_APPROVAL_DRILL_DIR") or "").strip()
    if mode == "dryrun" and not drill:
        raise ConfigError("演练档须配置 QIANSHU_APPROVAL_DRILL_DIR。")
    return ApprovalSettings(
        mode=mode,
        owner_address=owner,
        targets=tuple(raw_targets),
        live_since=live_since,
        daily_parse_limit=_positive(values, "QIANSHU_APPROVAL_DAILY_PARSE_LIMIT", 30, upper=1000),
        state_path=Path(state),
        replay_days=_positive(values, "QIANSHU_APPROVAL_REPLAY_DAYS", 365, upper=3660),
        replay_limit=_positive(values, "QIANSHU_APPROVAL_REPLAY_LIMIT", 100, upper=100000),
        drill_dir=Path(drill) if drill else None,
        drill_preface=(values.get("QIANSHU_APPROVAL_DRILL_PREFACE") or "").strip(),
    )
