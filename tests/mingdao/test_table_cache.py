"""0.6.5 明道云三张只读表本地缓存（Trace #221，G680）：合成替身，不连真实明道云。"""
import json
import logging
import stat
from datetime import UTC, datetime

import pytest

from qianshu.mingdao import flow as F
from qianshu.mingdao import table_cache as C
from qianshu.mingdao import web_read as W
from test_flow import COMPANY_A, TAG_ID, TARIFF_ID, env, tariff_env, web  # noqa: F401  （夹具复用）

DAY = 86400


@pytest.fixture
def cached(env, tmp_path):  # noqa: F811
    clock = [datetime.now(UTC).timestamp()]
    cache = C.TableCache(tmp_path / "mingdao-cache", clock=lambda: clock[0])

    def plan(**changes):
        results = env.make(web=env.web.reader(), cache=cache, **changes).plan(env.export(), "正式", COMPANY_A)
        assert len(results) == 1
        return results[0]

    return cache, clock, plan, tmp_path / "mingdao-cache"


def table_calls(web, table):  # noqa: F811
    from test_flow import WEB_TABLES
    return [c for c in web.calls if c[1] == WEB_TABLES[table]["worksheet_id"]]


def queried(web):  # noqa: F811
    """网页读接口收到的精确等于筛选值。"""
    return {f["values"][0] for body in web.bodies for f in body["filterControls"]}


def test_miss_writes_back_then_hit_without_web(env, cached):  # noqa: F811
    cache, _, plan, directory = cached
    first = plan()
    assert isinstance(first, F.Buildable), first
    assert not any("本地缓存" in a for a in first.item.adjustments)
    for table in ("company", "tag"):
        path = directory / f"{table}.json"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["schema"] == C.SCHEMA and all(e["fetched_at"].endswith("+00:00") for e in data["entries"].values())
        assert any(e["rows"] for e in data["entries"].values())
    assert not list(directory.glob("*.tmp"))
    env.web.bodies.clear()
    second = plan()
    assert isinstance(second, F.Buildable), second
    # 有结果的查询（公司中文名、同国公司、标签全名）都命中缓存不再查网页；只有上次为空的查询（代码列、_image 影子）照查。
    # 代码列按中文名查、标签 _image 影子这两个查询上次为空。
    assert queried(env.web) == {"合成标签_image", COMPANY_A}
    cells = {c["controlId"]: c["value"] for c in second.item.controls}
    assert json.loads(cells["c_tags"]) == [{"sid": TAG_ID}]
    today = datetime.fromtimestamp(cached[1][0], UTC).date().isoformat()
    assert {f"标签表按本地缓存（{today} 抓取）", f"公司表按本地缓存（{today} 抓取）"} <= set(second.item.adjustments)


def test_expired_requeries_per_table_ttl(env, cached):  # noqa: F811
    _, clock, plan, _ = cached
    assert isinstance(plan(), F.Buildable)
    env.web.bodies.clear()
    clock[0] += 2 * DAY   # 标签过期（1 天），公司未过期（7 天）
    env.web.tables["tag"][0]["f_tag_end"] = "2000-01-01 00:00:00"   # 网页上已改：重查后按新值判 R8
    result = plan()
    assert isinstance(result, F.Skip) and "R8" in result.reason
    assert "合成标签" in queried(env.web) and "C1" not in queried(env.web)   # 同国公司（有结果）仍命中


def test_ttl_override_from_private_config(tmp_path):
    target = tmp_path / ".private" / "cache-x"
    cache = C.TableCache.from_config({"web": {"cache_dir": str(target), "cache_ttl_hours": {"tag": 0.5}}},
                                     root=tmp_path)
    assert cache.directory == target.resolve() and cache.ttl == {"tag": 1800, "company": 7 * DAY, "tariff": DAY}
    default = C.TableCache.from_config({"web": {}}, root=tmp_path)
    assert default.directory == (tmp_path / C.DEFAULT_DIR).resolve()
    with pytest.raises(ValueError):
        C.TableCache(tmp_path, {"tag": "1"})


@pytest.mark.parametrize("directory", ["cache", "cache/", ".private/../cache", ".private", "/tmp/mingdao-cache"])
def test_cache_dir_outside_private_disables_cache(tmp_path, caplog, directory):
    with caplog.at_level(logging.WARNING, logger=C.__name__):
        assert C.TableCache.from_config({"web": {"cache_dir": directory}}, root=tmp_path) is None
    assert [r.getMessage() for r in caplog.records] == ["mingdao_cache_disabled reason=path"]
    assert not (tmp_path / "cache").exists()


def test_disabled_cache_falls_back_to_live_web(env, tmp_path):  # noqa: F811
    cache = C.TableCache.from_config({"web": {"cache_dir": "cache/"}}, root=tmp_path)
    for _ in range(2):
        env.web.calls.clear()
        result = env.make(web=env.web.reader(), cache=cache).plan(env.export(), "正式", COMPANY_A)[0]
        assert isinstance(result, F.Buildable), result
        assert table_calls(env.web, "tag") and table_calls(env.web, "company")   # 每次照查网页
        assert not any("本地缓存" in a for a in result.item.adjustments)
    assert not (tmp_path / "cache").exists()


def test_tariff_hit_writes_adjustment(tariff_env, tmp_path):  # noqa: F811
    clock = datetime.now(UTC).timestamp()
    cache = C.TableCache(tmp_path / ".private" / "mingdao-cache", clock=lambda: clock)

    def plan():
        results = tariff_env.make(web=tariff_env.web.reader(), cache=cache).plan(tariff_env.export(), "正式", COMPANY_A)
        assert len(results) == 1 and isinstance(results[0], F.Buildable), results
        return results[0].item

    first = plan()
    assert not any("资费表按本地缓存" in a for a in first.adjustments)
    tariff_env.web.calls.clear()
    second = plan()
    today = datetime.fromtimestamp(clock, UTC).date().isoformat()
    assert f"资费表按本地缓存（{today} 抓取）" in second.adjustments
    assert not table_calls(tariff_env.web, "tariff")
    cells = {c["controlId"]: c["value"] for c in second.controls}
    assert json.loads(cells["c_tariff"]) == [{"sid": TARIFF_ID}]


def test_company_hit_writes_adjustment(env, cached):  # noqa: F811
    _, clock, plan, _ = cached
    fetched = datetime.fromtimestamp(clock[0], UTC).date().isoformat()
    assert isinstance(plan(), F.Buildable)
    clock[0] += 2 * DAY   # 标签已过期、照查网页；公司（7 天）仍命中
    env.web.bodies.clear()
    result = plan()
    assert isinstance(result, F.Buildable), result
    assert f"公司表按本地缓存（{fetched} 抓取）" in result.item.adjustments
    assert not any(a.startswith("标签表按本地缓存") for a in result.item.adjustments)
    assert "C1" not in queried(env.web)


def test_empty_result_never_a_hit(env, cached):  # noqa: F811
    _, _, plan, directory = cached
    env.web.tables["tag"][0]["f_tag_name"] = "合成标签_旧"
    assert plan().reason == "缺标签：需配置人先建"
    env.web.calls.clear()
    env.web.tables["tag"][0]["f_tag_name"] = "合成标签"   # 配置人刚建好：下次照查网页，立即可查到
    result = plan()
    assert isinstance(result, F.Buildable), result
    assert table_calls(env.web, "tag")
    assert not any(a.startswith("标签表按本地缓存") for a in result.item.adjustments)   # 标签是网页现查所得


def test_web_failure_uses_stale_cache_with_adjustment(env, cached):  # noqa: F811
    _, clock, plan, _ = cached
    fetched = datetime.fromtimestamp(clock[0], UTC).date().isoformat()
    assert isinstance(plan(), F.Buildable)
    clock[0] += 3 * DAY
    env.web.valid = set()   # 网页会话失效，重登后仍失效
    result = plan()
    assert isinstance(result, F.Buildable), result
    assert f"标签表按本地缓存（{fetched} 抓取，网页现查失败）" in result.item.adjustments


def test_web_failure_without_cache_raises_as_before(env, cached):  # noqa: F811
    _, _, plan, directory = cached
    env.web.valid = set()
    result = plan()
    assert isinstance(result, F.Skip) and result.reason == F.LOGIN_EXPIRED
    assert not directory.exists() or not list(directory.iterdir())


def test_log_lines_have_no_query_values(env, cached, caplog):  # noqa: F811
    _, clock, plan, _ = cached
    with caplog.at_level(logging.INFO, logger=F.__name__):
        plan()
        plan()
        clock[0] += 3 * DAY
        env.web.valid = set()
        plan()
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("mingdao_cache")]
    assert {"mingdao_cache table=tag result=miss", "mingdao_cache table=tag result=hit",
            "mingdao_cache table=tag result=stale_fallback", "mingdao_cache table=company result=hit"} <= set(lines)
    text = "\n".join(lines)
    for value in ("合成标签", COMPANY_A, "AA", "C1", TAG_ID, "f_tag_name"):
        assert value not in text


def test_web_reader_config_accepts_cache_keys(env):  # noqa: F811
    env.config["flow"]["web"]["cache_dir"] = ".private/mingdao-cache"
    env.config["flow"]["web"]["cache_ttl_hours"] = {"tag": 12}
    reader = env.web.reader()
    assert set(reader.tables) == set(W.TABLES)
