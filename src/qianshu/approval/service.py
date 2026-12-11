"""060 主路常驻服务装配（Trace #221 S-1-4）。

`python -m qianshu --approval <档位私有文件> --env-file <业务私有配置> --mingdao-config <明道云私有配置>`：
按 `QIANSHU_APPROVAL_MODE` 装配新主路并单线程循环 `Engine.run_once`。050 试运行路径不再装配。

启动前拒绝（不连任何外部系统）：
- 档位不为 off 且 050 试运行开关（`MAIL_TRIAL_*_ENABLED`）为开（`config.approval_config`）；
- 测试档、正式档的存档分享范围 `FEISHU_ARCHIVE_LINK_SHARE_ENTITY` 不等于 `anyone_readable`（D14、产品文档 6.7；
  G648 撤回 G635 条件 1 的「仅租户内」）；演练档不写存档，只告警；
- 测试档、正式档缺配置负责人 open_id（产品文档 6.5 的建单结果、同意回复无法处理、存档失败、结果未知、写错停写须 @ 人）。
"""

from __future__ import annotations

import logging
import signal
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from threading import Event
from typing import Any

from dotenv import dotenv_values

from ..config import ApprovalSettings, ConfigError
from .ports import Mode

_LOG = logging.getLogger(__name__)
SHARE_KEY = "FEISHU_ARCHIVE_LINK_SHARE_ENTITY"
# D14 / 产品文档 6.7：存档文档「互联网上获得链接的人可阅读」，与 feishu/archive.py 的发布与核对一致（G648）。
SHARE_REQUIRED = "anyone_readable"
SHARE_REFUSED = "存档分享范围须为 anyone_readable（D14、G648），当前 FEISHU_ARCHIVE_LINK_SHARE_ENTITY 不符，测试档与正式档拒绝启动。"
SHARE_WARNING = "存档分享范围不是 anyone_readable（D14、G648）；演练档不写存档，仅提示，开测试档前须改正。"
CONFIGURATOR_KEY = "FEISHU_CONFIGURATOR_OPEN_ID"
CONFIGURATOR_REFUSED = "测试档、正式档须在业务私有配置登记 FEISHU_CONFIGURATOR_OPEN_ID（产品文档 6.5 须 @ 配置负责人的事件）。"
MAIL_KEYS = ("MAIL_HOST", "MAIL_PORT", "MAIL_USER", "MAIL_PASSWORD", "MAIL_FOLDER", "MAIL_SENT_FOLDER")
POLL_SECONDS = 300
LEGACY_PREFIX = "trial-050"
STATE_REFUSED = "060 台账须用 QIANSHU_APPROVAL_STATE_PATH 单独配置，且不得是 050 的 trial-050.* 状态文件。"


def check_share_scope(mode: str, config: Mapping[str, str]) -> str | None:
    """D14（G648）：测试 / 正式档分享范围不是 anyone_readable 即抛 ConfigError；演练档返回告警文字；合规返回 None。"""
    if Mode(mode) is Mode.OFF:
        return None
    value = (config.get(SHARE_KEY) or "").strip()
    if value == SHARE_REQUIRED:
        return None
    if Mode(mode) in (Mode.TEST, Mode.LIVE):
        raise ConfigError(SHARE_REFUSED)
    return SHARE_WARNING


def check_startup(settings: ApprovalSettings, business: Mapping[str, str]) -> list[str]:
    """不连外部系统的启动核对；返回演练档的告警。"""
    warnings = []
    # G646：台账只取 QIANSHU_APPROVAL_STATE_PATH（approval_config 未配置即拒绝），不用默认路径，也不得指向 050 状态文件。
    if settings.state_path is None or settings.state_path.name.startswith(LEGACY_PREFIX):
        raise ConfigError(STATE_REFUSED)
    warning = check_share_scope(settings.mode, business)
    if warning:
        warnings.append(warning)
    if Mode(settings.mode) in (Mode.TEST, Mode.LIVE) and not (business.get(CONFIGURATOR_KEY) or "").strip():
        raise ConfigError(CONFIGURATOR_REFUSED)
    return warnings


def read_business(env_file: Path) -> dict[str, str]:
    try:
        with env_file.open(encoding="utf-8-sig") as stream:
            values = dotenv_values(stream=stream, interpolate=False)
    except FileNotFoundError:
        raise ConfigError("业务私有配置文件不存在。") from None
    except (OSError, UnicodeError):
        raise ConfigError("无法读取业务私有配置文件。") from None
    return {key: value for key, value in values.items() if isinstance(value, str) and value.strip()}


def sensitive_values(business: Mapping[str, str], *extra: str) -> tuple[str, ...]:
    """出口比对登记值：明道云与飞书的凭据、网页会话 cookie 值等（Reporter / 存档的 sensitive_values）。"""
    keys = ("FEISHU_APP_SECRET", "FEISHU_APP_ID", "MINGDAO_PASSWORD", "MINGDAO_ACCOUNT", "MAIL_PASSWORD", "MAIL_USER",
            "ANTHROPIC_API_KEY", "AI_BACKUP_API_KEY")
    values = [business[key] for key in keys if business.get(key)]
    values += [value for value in extra if isinstance(value, str) and value.strip()]
    return tuple(dict.fromkeys(values))


ROUND_FAILURE_NOTICE = 3
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def install_stop_signals(stop: Event) -> Callable[[], None]:
    """SIGINT / SIGTERM 只置停止位，不在建单途中硬退：当前一轮跑完后 run_forever 退出（G655 第 6 条）。

    显式安装处理器，也覆盖 `nohup … &` 在非交互 shell 下继承来的 SIGINT 忽略。处理器里另起线程置位，
    避免信号恰好落在 Event 内部持锁时自锁。返回恢复原处理器的函数。
    """
    def stop_later(signum: int) -> None:
        _LOG.warning("approval_stop_signal signal=%d", signum)
        stop.set()

    def handler(signum, frame):  # noqa: ARG001
        # 处理器里不取锁（日志、Event 都有锁），另起线程完成。
        threading.Thread(target=stop_later, args=(signum,), daemon=True).start()

    previous = {signum: signal.signal(signum, handler) for signum in STOP_SIGNALS}

    def restore() -> None:
        for signum, old in previous.items():
            signal.signal(signum, old)

    return restore


def run_forever(engine: Any, stop: Event, *, interval: float = POLL_SECONDS,
                wait: Callable[[float], bool] | None = None) -> None:
    """单线程循环；每轮异常只记日志（不带内容），下一轮重试。邮箱读取失败在 Engine 内按 1 小时规则另报；
    逃出 run_once 的都是非邮箱类异常：连续 3 轮在群里报一次并 @ 配置负责人，恢复后再报一次（Fable P2）。"""
    from .ports import RoundsFailing, RoundsRecovered

    wait = wait or stop.wait
    report = getattr(engine, "report", None) or (lambda event: None)
    failures = 0
    while not stop.is_set():
        try:
            engine.run_once()
        except Exception as error:
            failures += 1
            _LOG.error("approval_round_failed error=%s consecutive=%d", type(error).__name__, failures)
            if failures == ROUND_FAILURE_NOTICE:
                report(RoundsFailing(failures))
        else:
            if failures >= ROUND_FAILURE_NOTICE:
                report(RoundsRecovered(failures))
            failures = 0
        if wait(interval):
            break


class MingdaoSession:
    """明道云网页会话（审核 #5 / #5a）：每次取用都现读登录状态文件，网页只读与建单共用；relogin 走现有登录脚本
    （scripts/check_mingdao_login.py，只尝试一次，不输出凭据）。新会话值出现时通知出口比对登记刷新。"""

    def __init__(self, state_file: Path, cookie_name: str, *, read: Callable[[Path, str], str] | None = None,
                 login: Callable[[], bool] | None = None) -> None:
        self.state_file = state_file
        self.cookie_name = cookie_name
        self._read = read or _read_session
        self._login = login or (lambda: _login_script(state_file))
        self.seen: list[str] = []
        self.listeners: list[Callable[[], None]] = []

    def token(self) -> str:
        value = self._read(self.state_file, self.cookie_name)
        if value not in self.seen:
            self.seen.append(value)
            for listener in self.listeners:
                listener()
        return value

    def relogin(self) -> None:
        if not self._login():
            raise RuntimeError("明道云重新登录未成功")
        _LOG.warning("mingdao_relogin ok=1")


def _read_session(state_file: Path, cookie_name: str) -> str:
    from ..mingdao import create_order as O

    return O.extract_token(O.decode(O.private_bytes(state_file)), cookie_name)


_ROOT = Path(__file__).resolve().parents[3]


def _login_script(state_file: Path) -> bool:
    """跑一次现有登录脚本；它把状态写到仓库 .private/mingdao-state.json，与本进程读取位置不同即不跑。"""
    import importlib.util
    import subprocess
    import sys

    def failed(reason: str) -> bool:
        # 0.6.4：重登失败一律留一行日志（只有原因类别，不带输出与凭据）。
        _LOG.warning("mingdao_relogin ok=0 reason=%s", reason)
        return False

    if state_file.resolve() != (_ROOT / ".private" / "mingdao-state.json").resolve():
        return failed("state_path_mismatch")
    # 登录脚本依赖 playwright（可选依赖组 mingdao-check）；装不上就不跑脚本。
    try:
        available = importlib.util.find_spec("playwright") is not None
    except Exception:
        available = False
    if not available:
        return failed("missing_dependency")
    try:
        done = subprocess.run([sys.executable, str(_ROOT / "scripts" / "check_mingdao_login.py")], cwd=_ROOT,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=300, check=False)
    except subprocess.TimeoutExpired:
        return failed("timeout")
    except Exception:
        return failed("error")
    if done.returncode != 0:
        return failed("returncode")
    return True


def build_engine(settings: ApprovalSettings, business: Mapping[str, str], mingdao_config: Path, *,
                 companies_file: Path | None = None, announce: Callable[[str], object] | None = None,
                 archive: Any = None, on_model_usage: Callable[[str, int, int], None] | None = None,
                 fill_call: Callable[[Mapping[str, str]], Any] | None = None) -> tuple[Any, Any]:
    """真实装配（连接在首轮 run_once 时才建立）。返回 (engine, ledger)。

    080 只读演练（S-1-2）可注入：announce 取代飞书群发送（Reporter 的遮盖与出口比对照旧，给了就不装配飞书通道）；
    archive 取代存档端口；on_model_usage(kind, input_tokens, output_tokens) 接收解析与补全的用量；fill_call 取代补全调用工厂。
    常驻主路不传，行为不变。"""
    from ..config import Config
    from ..mingdao import create_order as O
    from ..mingdao import flow as F
    from ..mingdao import official_read as R
    from ..mingdao import table_cache
    from ..mingdao import web_read as W
    from ..parse.model import configured_model, load_model_config
    from ..pipeline import Pipeline
    from . import Engine, Ledger
    from .adapters import ArchiveAdapter, ExportParser, MingdaoAdapter, ReportAdapter, record_url_factory
    from .mailbox import imap_reader

    env_file = Path(business["__env_file__"])
    config = Config({k: v for k, v in business.items() if not k.startswith("__")})
    mingdao = O.decode(O.private_bytes(mingdao_config))
    official = mingdao["official"]
    token, app = business.get(official["token_key"]), business.get(official["app_id_key"])
    if not (O.receipt(token) and O.receipt(app)):
        raise ConfigError("明道云官方接口凭据缺失。")
    # 审核 #5 / #5a：会话不在启动时固定；网页只读与建单共用同一 login（现读状态文件）与同一 relogin。
    session = MingdaoSession(mingdao_config.parent / "mingdao-state.json", mingdao["create"]["session_cookie"])
    options = (Path(O.__file__).resolve().parents[3] / "rules" / "parse-options.tsv").read_bytes()
    # 0.10.0：公司、标签、资费三张表改走官方接口（个人令牌 + 该表所属应用标识），不再依赖网页登录；
    # 网页只读客户端只留作建单前的登录有效性检查（建单仍发网页同款请求）。
    tables = R.from_config(mingdao["flow"], token)
    login_probe = W.from_config(mingdao["flow"], session.token, relogin=session.relogin)
    # 0.6.4：#225 清单（私有，缺失或读不懂时按无清单处理）接入明道云侧，作模型补全的默认值来源。
    # 0.6.5（G680）：公司、资费、标签表先查本地缓存（flow.web.cache_dir，缺省运行目录下 .private/mingdao-cache）。
    cache = table_cache.TableCache.from_config(mingdao["flow"])
    flow = F.Flow(mingdao, official_token=token, official_app_id=app, login_token=session.token,
                  options_data=options, web=tables, login_probe=login_probe, checklist=load_checklist(business),
                  shadow_tags=load_private_json(business, SHADOW_KEY, DEFAULT_SHADOW), cache=cache)
    secrets = [sensitive_values(business, token, app)]
    on_result = None
    if on_model_usage is not None:
        def on_result(result) -> None:
            on_model_usage("parse", _tokens(result.input_tokens, result.partial_input_tokens),
                           _tokens(result.output_tokens, result.partial_output_tokens))
    model = configured_model(load_model_config(env_file=env_file, config=config), on_result=on_result)

    def make_pipeline(on_review, day: date):
        # 0.6.3 F1：R8 标签结束日期只由明道云侧现查判定（MingdaoAdapter 的 R8 核对），解析侧不再加占位。
        return Pipeline(model=model, tag_dates={}, sensitive_values=secrets[0], companies_file=companies_file,
                        today=lambda: day, on_review=on_review, tag_end_checked_downstream=True)

    reporter = make_reporter(business, config, secrets[0], env_file, announce)
    mail = {key: business[key] for key in MAIL_KEYS if business.get(key)}
    mail.setdefault("MAIL_PORT", "993")

    @contextmanager
    def open_mail():
        with imap_reader(mail) as reader:
            yield reader

    if archive is None:
        archive = ArchiveAdapter(config, sensitive_values=secrets[0])
    session.listeners.append(lambda: refresh_outlets(secrets, sensitive_values(business, token, app, *session.seen),
                                                     reporter, archive))
    try:
        session.token()   # 先登记当前会话值进出口比对；状态文件缺失或读不懂不阻止启动，交给登录检查与重登
    except Exception:
        _LOG.warning("mingdao_session_unreadable count=1")
    ledger = Ledger(settings.state_path)
    engine = Engine(settings, ledger, open_mail=open_mail, parser=ExportParser(make_pipeline),
                    mingdao=MingdaoAdapter(flow), archive=archive,
                    reporter=ReportAdapter(reporter, record_url_factory(config), settings.mode),
                    filler=build_filler(config, call=fill_call))
    return engine, ledger


def make_reporter(business: Mapping[str, str], config: Any, secrets: tuple[str, ...], env_file: Path,
                  announce: Callable[[str], object] | None = None) -> Any:
    """群汇报出口：announce 为 None 时装配飞书发送通道（常驻主路）；演练注入时不读飞书配置、不建通道。
    两种情况遮盖与出口比对都由 Reporter 照旧完成。"""
    from ..feishu.report import Reporter

    if announce is None:
        from ..feishu.sdk import _Transport
        from ..feishu.settings import load_settings

        announce = _Transport(load_settings(env_file), None, time.time).announce
    return Reporter(announce, (business.get(CONFIGURATOR_KEY, ""), "配置负责人"), config, sensitive_values=secrets)


def _tokens(full: Any, partial: Any) -> int:
    """解析调用的用量：完整回复取 input/output_tokens，中途断开取 partial_*；都拿不到记 0。"""
    for value in (full, partial):
        if type(value) is int and value >= 0:
            return value
    return 0


CHECKLIST_KEY = "QIANSHU_CHECKLIST_PATH"
DEFAULT_CHECKLIST = Path(".private/country-playbook/checklist.json")
FILL_PROMPT_KEY = "QIANSHU_FILL_PROMPT_PATH"


SHADOW_KEY = "QIANSHU_SHADOW_TAGS_PATH"
DEFAULT_SHADOW = Path(".private/history-pairs/packages/shadow_tags.json")


def load_private_json(business: Mapping[str, str], key: str, default: Path) -> Any:
    """私有 JSON（如 #225 shadow_tags.json）：路径取业务私有配置 key，缺省为运行目录下 default；读不到返回 None。"""
    import json

    path = Path(business.get(key) or default)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _LOG.warning("approval_private_json_unavailable key=%s", key)
        return None


def load_checklist(business: Mapping[str, str]) -> Any:
    """#225 清单（schema qianshu-country-checklist/2）；路径取业务私有配置 QIANSHU_CHECKLIST_PATH，缺省为
    运行目录下 .private/country-playbook/checklist.json。读不到或不是 JSON 时返回 None（按无清单处理）。"""
    import json

    path = Path(business.get(CHECKLIST_KEY) or DEFAULT_CHECKLIST)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _LOG.warning("approval_checklist_unavailable count=1")
        return None


def build_filler(config: Mapping[str, str], *, call: Callable[[Mapping[str, str]], Any] | None = None) -> Any:
    """0.6.4 模型补全：沿用解析的主用模型配置；提示取私有 QIANSHU_FILL_PROMPT_PATH，缺省用 rules/fill-prompt.md。
    装配失败时不补全（相关条目照旧交人工），只记一条告警。"""
    from .fill import ModelFiller, anthropic_call, load_prompt

    try:
        private = config.get(FILL_PROMPT_KEY)
        system = load_prompt(_ROOT / "rules", Path(private) if private else None)
        return ModelFiller((call or anthropic_call)(config), system)
    except Exception as error:
        _LOG.warning("approval_filler_unavailable error=%s", type(error).__name__)
        return None


def refresh_outlets(holder: list, values: tuple[str, ...], reporter: Any, archive: Any) -> None:
    """新会话值出现后，解析、群汇报与存档的出口比对一律改用含新旧会话值的登记（审核 #5）。"""
    from ..feishu.archive import outlet_guard

    holder[0] = values
    reporter.sensitive_values = tuple(values)
    reporter.guard = outlet_guard(reporter.config, reporter.sensitive_values)
    archive.sensitive = tuple(v for v in values if v)


def main(args: Any) -> int:
    """__main__ --approval 入口。返回进程退出码。"""
    import sys

    from ..config import approval_config
    from ..logs import setup_logging

    try:
        settings = approval_config(args.approval, trial_path=args.trial_switches)
        if Mode(settings.mode) is Mode.OFF:
            print("060 档位为关，新主路不启动。", file=sys.stderr)
            return 0
        if args.mingdao_config is None:
            raise ConfigError("060 主路须指定 --mingdao-config。")
        business = read_business(args.env_file)
        for warning in check_startup(settings, business):
            print(warning, file=sys.stderr)
        setup_logging(business)
        business["__env_file__"] = str(args.env_file)
        engine, ledger = build_engine(settings, business, args.mingdao_config, companies_file=args.companies_file)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception as error:
        print(f"060 主路装配失败（{type(error).__name__}），请核对私有配置。", file=sys.stderr)
        return 1
    stop = Event()
    restore = install_stop_signals(stop)
    try:
        # 启动时先查一次明道云登录（审核 #5）：失效则重登一次，仍失效在群里报，之后每轮占用申请前再查。
        if Mode(settings.mode) in (Mode.TEST, Mode.LIVE) and hasattr(engine, "login_ready"):
            engine.login_ready()
        run_forever(engine, stop)
    except KeyboardInterrupt:
        stop.set()
    finally:
        restore()
        ledger.close()
    return 0


# ---------------------------------------------------------------- 0.6.4.3 守望者一次性命令 delete-test（G696）

RUN_DIR = Path(".private/run")
RUN_FILES = ("approval-060.pgid", "approval-060.pid")
DELETE_REFUSED_MARKS = ("官方删除被拒", "删除请求未确认", "删除后回读", "回读仍见记录", "删除调用")


def main_running(run_dir: Path = RUN_DIR) -> bool:
    """常驻主路是否在跑：运行目录下登记的进程组 / 进程号仍存活即算在跑；文件读不懂按在跑处理（宁可拒绝）。"""
    import os

    for name, probe in zip(RUN_FILES, (os.killpg, os.kill)):
        path = run_dir / name
        if not path.exists():
            continue
        try:
            number = int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return True
        if number <= 1:
            return True
        try:
            probe(number, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            return True
        return True
    return False


def _delete_retry_eligible(row: Any) -> str | None:
    """返回不处理的原因；None 表示可处理（测试单、删除前置失败、删除请求从未发出）。"""
    from ..mingdao.flow import HISTORY_OTHER, HISTORY_UNPROVEN, TEST_PREFIX

    if not row["test"]:
        return "不是测试单"
    if not str(row["name"]).startswith(TEST_PREFIX):
        return "名称不以【测试】开头"
    if row["status"] != "delete_failed":
        return f"状态为 {row['status']}，不是删除前置失败"
    if not row["record_id"]:
        return "台账没有记录 ID"
    detail = row["detail"] or ""
    if any(mark in detail for mark in DELETE_REFUSED_MARKS):
        return "删除请求已发出过，不重发"
    if detail in (HISTORY_UNPROVEN, HISTORY_OTHER) or detail.endswith("未删除"):
        return None
    return "失败原因不是删除前置失败"


def delete_test_once(ledger: Any, mingdao: Any, now: Callable[[], Any], *,
                     send_id: int | None = None) -> tuple[int, str]:
    """处理一条删除前置失败的测试单：先登记 deleting，再按主路同一 delete_test 只发一次。返回 (退出码, 输出行)。"""
    from .ports import Deleted, Failed

    rows = ledger.sends()
    if send_id is not None:
        rows = [row for row in rows if row["id"] == send_id]
        if not rows:
            return 2, f"send {send_id}：台账无此行"
        why = _delete_retry_eligible(rows[0])
        if why is not None:
            return 2, f"send {send_id}：拒绝（{why}）"
        row = rows[0]
    else:
        candidates = [row for row in rows if _delete_retry_eligible(row) is None]
        if not candidates:
            return 2, "没有可处理的删除前置失败测试单"
        row = candidates[0]
    record_id = row["record_id"]
    ledger.update_send(row["id"], "deleting", now(), detail=row["detail"])
    try:
        result = mingdao.delete_test(record_id, row["name"])
    except Exception:
        from .ports import Unknown
        result = Unknown("删除调用异常")
    outcome = "deleted" if isinstance(result, Deleted) else "failed" if isinstance(result, Failed) else "unknown"
    reason = getattr(result, "reason", "") or ""
    ledger.update_send(row["id"], f"delete_{outcome}", now(), detail=reason or None)
    _LOG.warning("approval_delete_test_command send=%d outcome=%s", row["id"], outcome)
    line = f"send {row['id']}：{outcome}（{reason or '回读确认记录不存在'}），名称 {row['name']}，记录 {record_id[:8]}…"
    return (0 if outcome == "deleted" else 1), line


def delete_test_main(args: Any, *, run_dir: Path = RUN_DIR) -> int:
    """`python -m qianshu --approval … --env-file … --mingdao-config … delete-test [--id N]`。"""
    import sys
    from datetime import datetime, timezone

    from ..config import approval_config
    from ..logs import setup_logging

    if main_running(run_dir):
        print("060 常驻主路正在运行，请先停止再执行 delete-test。", file=sys.stderr)
        return 2
    try:
        settings = approval_config(args.approval, trial_path=args.trial_switches)
        if settings.state_path is None or settings.state_path.name.startswith(LEGACY_PREFIX):
            raise ConfigError(STATE_REFUSED)
        if not settings.state_path.exists():
            raise ConfigError("060 台账不存在。")
        if args.mingdao_config is None:
            raise ConfigError("delete-test 须指定 --mingdao-config。")
        business = read_business(args.env_file)
        setup_logging(business)
        mingdao = build_delete_adapter(business, args.mingdao_config)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception as error:
        print(f"delete-test 装配失败（{type(error).__name__}），请核对私有配置。", file=sys.stderr)
        return 1
    from .ledger import Ledger

    ledger = Ledger(settings.state_path)
    try:
        code, line = delete_test_once(ledger, mingdao, lambda: datetime.now(timezone.utc), send_id=args.id)
    finally:
        ledger.close()
    print(line, file=sys.stdout if code == 0 else sys.stderr)
    return code


def build_delete_adapter(business: Mapping[str, str], mingdao_config: Path) -> Any:
    """只装配官方接口（删前回读、状态历史、删除）；不连网页只读、邮箱、飞书与模型。"""
    from ..mingdao import create_order as O
    from ..mingdao import flow as F
    from .adapters import MingdaoAdapter

    mingdao = O.decode(O.private_bytes(mingdao_config))
    official = mingdao["official"]
    token, app = business.get(official["token_key"]), business.get(official["app_id_key"])
    if not (O.receipt(token) and O.receipt(app)):
        raise ConfigError("明道云官方接口凭据缺失。")
    options = (Path(O.__file__).resolve().parents[3] / "rules" / "parse-options.tsv").read_bytes()

    def no_session() -> str:
        raise RuntimeError("delete-test 不使用网页会话")

    flow = F.Flow(mingdao, official_token=token, official_app_id=app, login_token=no_session, options_data=options)
    return MingdaoAdapter(flow)
