"""节目包包名归一与私有别名表（#225 交付，schema「qianshu-pkg-aliases/N」，N≥2）。

别名表按公司 ID 分组。公司 ID 可以直接等于公司对照表的「公司内部编号」，
也可以经可选的编号对照表（两列：公司内部编号、公司ID）换算。
别名表须经审核后钉定（G625）：守望者在登记文件（sha256sum 格式，每行「sha256  文件名」）里登记审核通过那一版，
私有配置 .env 只写登记文件的路径（PACKAGE_PINS_FILE）。加载前按登记值校验；登记文件缺失、未登记该文件、
sha256 不符、版本低于 3 或未知、结构无效时一律视为没有别名表，只做归一匹配，并记一条告警日志。
同目录的 extra_rows.json（加包规则）与 shadow_tags.json（G624 Q4）解析侧不加载。
"""

import csv
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path

DEFAULT_ALIASES_FILE = Path(".private/package-aliases.json")
DEFAULT_COMPANY_IDS_FILE = Path(".private/company-ids.tsv")
DEFAULT_ENV_FILE = Path(".env")
PINS_KEY = "PACKAGE_PINS_FILE"
SCHEMA_PREFIX = "qianshu-pkg-aliases/"
MIN_SCHEMA_VERSION = 3
MIN_DISTINCT_DOCS = 2
_COMPANY_IDS_HEADER = ["公司内部编号", "公司ID"]
_LOG = logging.getLogger(__name__)
_SEPARATORS = re.compile(r"[\s_\-－—–]+")


def normalize_package_name(name: str) -> str:
    """大小写、空格、下划线与连字符归一：「XA gold」「xa-Gold」都归一为「xa_gold」。"""
    return _SEPARATORS.sub("_", name.strip()).strip("_").casefold()


@dataclass(frozen=True, repr=False)
class PackageAliases:
    """公司 ID -> {归一后的简称: 包名}。只收 conflict=false 且独立原稿数达标的条目。"""

    by_company: dict[str, dict[str, str]] = field(default_factory=dict)
    company_ids: dict[str, str] = field(default_factory=dict)

    def lookup(self, internal_number: str | None, name: str) -> str | None:
        if internal_number is None:
            return None
        key = self.company_ids.get(internal_number, internal_number)
        return self.by_company.get(key, {}).get(normalize_package_name(name))


def _schema_version(schema: object) -> int | None:
    if not isinstance(schema, str) or not schema.startswith(SCHEMA_PREFIX):
        return None
    suffix = schema.removeprefix(SCHEMA_PREFIX)
    return int(suffix) if suffix.isdecimal() else None


def decode_package_aliases(data: bytes) -> PackageAliases:
    try:
        document = json.loads(data.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        _LOG.warning("节目包别名表不是有效 JSON，按无别名表处理")
        return PackageAliases()
    version = _schema_version(document.get("schema") if isinstance(document, dict) else None)
    if version is None or version < MIN_SCHEMA_VERSION:
        _LOG.warning("节目包别名表 schema 不符（须为 %s%d 及以上），按无别名表处理",
                     SCHEMA_PREFIX, MIN_SCHEMA_VERSION)
        return PackageAliases()
    companies = document.get("companies")
    if not isinstance(companies, dict):
        _LOG.warning("节目包别名表缺少公司分组，按无别名表处理")
        return PackageAliases()
    by_company: dict[str, dict[str, str]] = {}
    for company_id, entries in companies.items():
        if not isinstance(entries, list):
            continue
        chosen: dict[str, set[str]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            alias, package = entry.get("alias"), entry.get("package_name")
            docs = entry.get("distinct_docs")
            if (entry.get("conflict") is not False or type(docs) is not int or docs < MIN_DISTINCT_DOCS
                    or not isinstance(alias, str) or not isinstance(package, str)
                    or not alias.strip() or not package.strip()):
                continue
            if entry.get("catalog_twin_platform") is not False:
                # 公司另一平台有同名包，或该标记缺失：一律不采用（审核修复 11）。
                continue
            chosen.setdefault(normalize_package_name(alias), set()).add(package.strip())
        # 同一简称在同公司指向多个包时不采用。
        unique = {alias: next(iter(names)) for alias, names in chosen.items() if len(names) == 1}
        if unique:
            by_company[str(company_id)] = unique
    return PackageAliases(by_company)


def decode_company_ids(data: bytes) -> dict[str, str]:
    try:
        reader = csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), delimiter="\t", strict=True)
        if next(reader, None) != _COMPANY_IDS_HEADER:
            raise ValueError
        mapping = {}
        for cells in reader:
            if not cells:
                continue
            number, company_id = (cell.strip() for cell in cells)
            if not number or not company_id or number in mapping:
                raise ValueError
            mapping[number] = company_id
        return mapping
    except (UnicodeError, ValueError, csv.Error):
        _LOG.warning("公司编号对照表格式无效")
        return {}


def pins_file_from_config(env_file: Path = DEFAULT_ENV_FILE) -> Path | None:
    """从私有配置读取登记文件路径。只读这一个键。"""
    from dotenv import dotenv_values

    try:
        with env_file.open(encoding="utf-8-sig") as stream:
            value = dotenv_values(stream=stream, interpolate=False).get(PINS_KEY)
    except (OSError, UnicodeError):
        return None
    return Path(value.strip()) if value and value.strip() else None


def read_pins(path: Path | None) -> dict[str, str] | None:
    """读 sha256sum 格式的登记文件：文件名 -> sha256。缺失或格式无效返回 None。"""
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    pins = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line.strip())
        if match is None:
            return None
        pins[Path(match.group(2).strip()).name] = match.group(1).lower()
    return pins


def pin_status(path: Path, pins: dict[str, str] | None) -> str:
    """钉定校验结果：一致 / 不符 / 未登记 / 登记文件缺失 / 文件缺失。"""
    if pins is None:
        return "登记文件缺失"
    if path.name not in pins:
        return "未登记"
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "文件缺失"
    return "一致" if digest == pins[path.name] else "不符"


def load_package_aliases(path: Path = DEFAULT_ALIASES_FILE,
                         company_ids_path: Path | None = DEFAULT_COMPANY_IDS_FILE, *,
                         pins_file: Path | None = None, env_file: Path = DEFAULT_ENV_FILE) -> PackageAliases:
    """别名表与公司编号对照表都先按同一登记文件校验 sha256 再加载（G625）。"""
    try:
        data = path.read_bytes()
    except OSError:
        # 别名表缺失是正常情形（未部署），只做归一匹配。
        return PackageAliases()
    pins = read_pins(pins_file or pins_file_from_config(env_file))
    if pins is None:
        _LOG.warning("钉定登记文件缺失或无效（%s），节目包别名表拒绝加载，只做包名归一匹配", PINS_KEY)
        return PackageAliases()
    if hashlib.sha256(data).hexdigest() != pins.get(path.name, ""):
        _LOG.warning("节目包别名表 sha256 与登记值不符或未登记，拒绝加载，只做包名归一匹配")
        return PackageAliases()
    aliases = decode_package_aliases(data)
    if not aliases.by_company:
        return aliases
    # 对照表决定别名归到哪家公司：缺失、读失败、未登记、不符或无效时，别名表整张不用（收敛轮 7）。
    try:
        ids_data = company_ids_path.read_bytes() if company_ids_path is not None else None
    except OSError:
        ids_data = None
    if ids_data is None or hashlib.sha256(ids_data).hexdigest() != pins.get(company_ids_path.name, ""):
        _LOG.warning("公司编号对照表缺失、读失败或 sha256 与登记值不符，节目包别名表拒绝加载，只做包名归一匹配")
        return PackageAliases()
    ids = decode_company_ids(ids_data)
    if not ids:
        _LOG.warning("公司编号对照表无效，节目包别名表拒绝加载，只做包名归一匹配")
        return PackageAliases()
    return PackageAliases(aliases.by_company, ids)
