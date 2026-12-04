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


def run_forever(engine: Any, stop: Event, *, interval: float = POLL_SECONDS,
                wait: Callable[[float], bool] | None = None) -> None:
    """单线程循环；每轮异常只记日志（不带内容），下一轮重试。"""
    wait = wait or stop.wait
    while not stop.is_set():
        try:
            engine.run_once()
        except Exception as error:
            _LOG.error("approval_round_failed error=%s", type(error).__name__)
        if wait(interval):
            break


def build_engine(settings: ApprovalSettings, business: Mapping[str, str], mingdao_config: Path, *,
                 companies_file: Path | None = None) -> tuple[Any, Any]:
    """真实装配（连接在首轮 run_once 时才建立）。返回 (engine, ledger)。"""
    from ..config import Config
    from ..feishu.report import Reporter
    from ..feishu.sdk import _Transport
    from ..feishu.settings import load_settings
    from ..mingdao import create_order as O
    from ..mingdao import flow as F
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
    state_file = mingdao_config.parent / "mingdao-state.json"

    def login() -> str:
        return O.extract_token(O.decode(O.private_bytes(state_file)), mingdao["create"]["session_cookie"])

    cookie = login()
    options = (Path(O.__file__).resolve().parents[3] / "rules" / "parse-options.tsv").read_bytes()
    web = W.from_config(mingdao["flow"], login)
    flow = F.Flow(mingdao, official_token=token, official_app_id=app, login_token=cookie, options_data=options,
                  web=web)
    secrets = sensitive_values(business, token, app, cookie)
    model = configured_model(load_model_config(env_file=env_file, config=config))

    def make_pipeline(on_review, day: date):
        return Pipeline(model=model, tag_dates={}, sensitive_values=secrets, companies_file=companies_file,
                        today=lambda: day, on_review=on_review)

    feishu = load_settings(env_file)
    transport = _Transport(feishu, None, time.time)
    reporter = Reporter(transport.announce, (business.get(CONFIGURATOR_KEY, ""), "配置负责人"), config,
                        sensitive_values=secrets)
    mail = {key: business[key] for key in MAIL_KEYS if business.get(key)}
    mail.setdefault("MAIL_PORT", "993")

    @contextmanager
    def open_mail():
        with imap_reader(mail) as reader:
            yield reader

    ledger = Ledger(settings.state_path)
    engine = Engine(settings, ledger, open_mail=open_mail, parser=ExportParser(make_pipeline),
                    mingdao=MingdaoAdapter(flow), archive=ArchiveAdapter(config, sensitive_values=secrets),
                    reporter=ReportAdapter(reporter, record_url_factory(config), settings.mode))
    return engine, ledger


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
    try:
        run_forever(engine, stop)
    except KeyboardInterrupt:
        stop.set()
    finally:
        ledger.close()
    return 0
