"""明道云三张只读表（公司、资费、标签）的本地缓存（Trace #221 0.6.5，G680）。

每张表一个文件 `<cache_dir>/<table>.json`（缺省 `.private/mingdao-cache/`，私有配置 `flow.web.cache_dir` 可改），
按（表, 关键词, 精确等于条件）记查询所得的行列表与抓取时刻（UTC）。空结果从不当命中，每次照查网页，
只在网页查询失败时作兜底（公司表按中文名、代码两列各查一次，标签另查 `_image` 影子，总有一列为空；
空结果若不登记，网页失败时整条兜底不成立）。写入先写同目录临时文件再 rename，权限 0600。
有效期缺省 资费 1 天、公司 7 天、标签 1 天，私有配置 `flow.web.cache_ttl_hours.<table>` 可覆盖。
读取顺序与兜底由 `flow.Lookup.web_rows` 决定；本模块只管读写文件，不发任何网络请求。
"""

import json
import logging
import os
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

TABLES = ("company", "tag", "tariff")
DEFAULT_DIR = Path(".private/mingdao-cache")
DEFAULT_TTL_HOURS = {"tariff": 24, "company": 24 * 7, "tag": 24}
SCHEMA = "qianshu-mingdao-cache/1"
_LOG = logging.getLogger(__name__)


def _key(keyword, equals):
    return json.dumps([keyword, *(list(equals) if equals is not None else [None, None, None])], ensure_ascii=False)


class TableCache:
    def __init__(self, directory=DEFAULT_DIR, ttl_hours=None, *, clock=time.time):
        self.directory = Path(directory)
        hours = {**DEFAULT_TTL_HOURS, **(ttl_hours or {})}
        if not all(isinstance(hours.get(t), (int, float)) and not isinstance(hours[t], bool) and hours[t] >= 0
                   for t in TABLES):
            raise ValueError("缓存有效期配置无效")
        self.ttl = {t: float(hours[t]) * 3600 for t in TABLES}
        self.clock = clock

    @classmethod
    def from_config(cls, flow_config, *, clock=time.time, root=None):
        """`flow.web.cache_dir`（缺省 .private/mingdao-cache）与 `flow.web.cache_ttl_hours.<table>`。
        目录解析后须在运行目录（`root`，缺省当前目录）的 `.private/` 之内，否则不启用缓存：返回 None 并记
        `mingdao_cache_disabled reason=path`，之后每次照查网页。"""
        web = flow_config.get("web") if isinstance(flow_config, dict) else None
        web = web if isinstance(web, dict) else {}
        base = Path(root) if root is not None else Path.cwd()
        try:
            directory = (base / Path(web.get("cache_dir") or DEFAULT_DIR)).resolve()
            allowed = (base / ".private").resolve()
            inside = directory != allowed and directory.is_relative_to(allowed)
        except (OSError, TypeError, ValueError, RuntimeError):
            inside = False
        if not inside:
            _LOG.warning("mingdao_cache_disabled reason=path")
            return None
        return cls(directory, web.get("cache_ttl_hours"), clock=clock)

    def _path(self, table):
        if table not in TABLES:
            raise ValueError("缓存表不在三张只读表内")
        return self.directory / f"{table}.json"

    def _load(self, table):
        try:
            data = json.loads(self._path(table).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entries = data.get("entries") if isinstance(data, dict) and data.get("schema") == SCHEMA else None
        return entries if isinstance(entries, dict) else {}

    def get(self, table, keyword, equals):
        """返回 (rows, 抓取时刻 datetime, 是否未过期)；没有或读不懂返回 None。"""
        entry = self._load(table).get(_key(keyword, equals))
        if not isinstance(entry, dict) or not isinstance(entry.get("rows"), list):
            return None
        try:
            fetched = datetime.fromisoformat(entry["fetched_at"])
        except (KeyError, TypeError, ValueError):
            return None
        if fetched.tzinfo is None:
            return None
        age = self.clock() - fetched.timestamp()
        # 空结果从不算命中（刚建的标签、资费行不会被判成缺），只在网页查询失败时作兜底。
        return entry["rows"], fetched.astimezone(UTC), bool(entry["rows"]) and 0 <= age < self.ttl[table]

    def put(self, table, keyword, equals, rows):
        """写回一条查询结果。空列表只登记「查过且为空」供网页失败时兜底，读取时从不当命中。"""
        path = self._path(table)
        entries = self._load(table)
        entries[_key(keyword, equals)] = {
            "fetched_at": datetime.fromtimestamp(self.clock(), UTC).isoformat(), "rows": rows}
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle, temp = tempfile.mkstemp(prefix=f".{table}.", suffix=".tmp", dir=self.directory)
        try:
            os.fchmod(handle, 0o600)
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump({"schema": SCHEMA, "entries": entries}, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
