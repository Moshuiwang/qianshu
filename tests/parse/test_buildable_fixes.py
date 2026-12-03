"""#221 S-1-6 首轮审核修复（Fable P1-1/P1-2，astra #1～#8 及顺手修）。全部为合成文本与合成销售品。"""

import hashlib
import importlib.util
import json
import logging
from pathlib import Path

import pytest

from qianshu.parse.package_aliases import load_package_aliases
from tests.parse.test_benefits import card_text, field, scenario
from tests.parse.test_buildable_rules import (
    NUMBER, alias_document, alias_entry, levels, package_case, run, write_aliases,
)
from tests.protocol_fixtures import quote, statement

ROOT = Path(__file__).resolve().parents[2]


def pairs_of(draft):
    return [(row.current_package, row.gift_package) for row in draft.packages.value]


def pending(draft):
    return draft.packages.value is None and draft.packages.uncertainty is not None


# ---------- 1. 按平台配对，受赠包与当前包同平台 ----------

def test_parallel_pairs_by_platform_name_not_position():
    body, reply = package_case("升级权益", [("XA/XB Gold", "XB/XA Silver")], ["XA/XB Gold 升 XB/XA Silver"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XA_Silver", "XB_Silver"))
    assert sorted(pairs_of(draft)) == [("XA_Gold", "XA_Silver_copy"), ("XB_Gold", "XB_Silver_copy")]


def test_parallel_current_with_single_gift_is_pending():
    body, reply = package_case("升级权益", [("XA/XB Gold", "Silver")], ["XA/XB Gold 升 Silver"])
    assert pending(run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XA_Silver")))


def test_unprefixed_gift_only_on_other_platform_is_pending():
    body, reply = package_case("升级权益", [("XB_Gold", "Silver")], ["XB_Gold 升 Silver"])
    assert pending(run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XA_Silver")))


def test_explicit_prefixed_gift_on_other_platform_is_kept():
    body, reply = package_case("升级权益", [("XB_Gold", "XA_Silver")], ["XB_Gold 升 XA_Silver"])
    draft = run(body, reply, offers=levels("XB_Gold", "XA_Silver"))
    assert pairs_of(draft) == [("XB_Gold", "XA_Silver_copy")]


# ---------- 2. 尾段匹配只剥一段平台前缀 ----------

def test_tail_match_strips_only_one_platform_segment():
    body, reply = package_case("赠送时长", [("Plus", None)], ["Plus 包用户"])
    assert pending(run(body, reply, offers=levels("XA_Gold_Plus")))
    body, reply = package_case("赠送时长", [("Gold Plus", None)], ["Gold Plus 包用户"])
    assert pairs_of(run(body, reply, offers=levels("XA_Gold_Plus"))) == [("XA_Gold_Plus", "XA_Gold_Plus_copy")]


# ---------- 3. 引文完整词界，显式平台不得丢 ----------

def test_name_must_match_whole_word_in_quote():
    body, reply = package_case("赠送时长", [("Gold", None)], ["GoldPlus 包用户"])
    assert pending(run(body, reply, offers=levels("XA_Gold")))


def test_parallel_written_platforms_must_all_appear():
    body, reply = package_case("赠送时长", [("XB Gold", None)], ["XA/XB Gold 包用户"])
    assert pending(run(body, reply, offers=levels("XA_Gold", "XB_Gold")))
    body, reply = package_case("赠送时长", [("Gold", None)], ["XA/XB Gold 包用户"])
    assert pending(run(body, reply, offers=levels("XA_Gold")))


# ---------- 4. 按完整集合判歧义，别名不能消除当前歧义 ----------

def test_alias_cannot_resolve_current_ambiguity(tmp_path):
    aliases = write_aliases(tmp_path, alias_document([alias_entry("gold", "XB_Gold")]))
    body, reply = package_case("赠送时长", [("GOLD", None)], ["GOLD 包用户"])
    assert pending(run(body, reply, offers=levels("XA_Gold", "XB_Gold"), aliases=aliases))


def test_duplicate_records_on_one_platform_count_as_ambiguous():
    body, reply = package_case("赠送时长", [("Gold", None)], ["Gold 包用户"])
    assert pending(run(body, reply, offers=levels("XA_Gold", "XA_Gold", "XB_Gold")))


# ---------- 5. 档位与具体包混列 ----------

@pytest.mark.parametrize("status", ["歧义", "带条件"])
def test_pending_tier_makes_whole_packages_pending_but_keeps_rows(status):
    body, reply = package_case("赠送时长", [("XA_Gold", None)], ["XA_Gold 与高档包用户"])
    reply["policies"][0]["fields"]["package_tiers"] = statement(
        status, value=[dict(role="当前包", tier="高")], evidence=[quote(body, "高档包")])
    draft = run(body, reply, offers=levels("XA_Gold"))
    assert pending(draft)
    shown = [candidate.value for candidate in draft.packages.uncertainty.candidates]
    assert any(isinstance(value, list) and value and value[0].current_package == "XA_Gold" for value in shown)


# ---------- 6. 升级赠送天数须两条引文且不与明示时长冲突 ----------

COVER = "升级覆盖整个充值期"
UPGRADE_TERMS = "充一个月占位甲包，升级看占位乙包"


@pytest.mark.parametrize("sentence", ["充多久升多久", "整个充值期都升级", "升级覆盖整个充值期"])
def test_cover_wordings_from_prompt_are_accepted(sentence):
    assert _cover(cover_text=sentence).gift_days.value == 30


def _cover(terms=UPGRADE_TERMS, *, recharge_quote=True, cover=True, gift=30, cover_text=COVER):
    evidence = [*([terms] if recharge_quote else []), *([cover_text] if cover else [])] or [terms]
    body, reply = scenario(
        "升级权益", benefit_type=field("升级权益", terms), recharge_days=field(30, terms),
        packages=field([{"current_package": "占位甲包", "gift_package": "占位乙包"}], "① 占位甲包", terms),
        gift_days=field({"quantity": gift, "unit": "天"}, *evidence),
        user_scope=field("占位用户", "适用占位用户", cover_text))
    reply["policies"][0]["fields"]["gift_days"]["reason_code"] = "upgrade_covers_recharge"
    return run(body, reply, offers=levels())


def test_cover_with_both_quotes_is_accepted():
    draft = _cover()
    assert draft.gift_days.value == 30 and draft.gift_days.uncertainty is None


def test_cover_without_recharge_quote_is_pending():
    assert _cover(recharge_quote=False).gift_days.uncertainty is not None


def test_cover_without_cover_sentence_is_pending():
    assert _cover(cover=False).gift_days.uncertainty is not None


def test_cover_conflicting_with_written_gift_duration_is_pending():
    # 合成条款写明「充一个月……送七天」，模型却按覆盖整个充值期报 30 天。
    assert _cover("充一个月占位甲包，送七天占位乙包").gift_days.uncertainty is not None


# ---------- 7. 共享前言纳入短语扫描 ----------

def _shift(node, offset):
    if isinstance(node, dict):
        if {"source_id", "start", "end"} <= node.keys():
            node["start"] += offset
            node["end"] += offset
        for value in node.values():
            _shift(value, offset)
    elif isinstance(node, list):
        for value in node:
            _shift(value, offset)


def test_shared_preamble_phrase_blocks_scope():
    body, reply = scenario("赠送时长")
    preamble = "本批活动仅限在线状态用户参加。\n"
    _shift(reply, len(preamble))
    draft = run(preamble + body, reply, offers=levels())
    assert draft.user_scope.uncertainty is not None


# ---------- 8. 显式「缺证据」判待核 ----------

def test_explicit_unsupported_conditions_block():
    body, reply = scenario("赠送时长")
    reply["policies"][0]["fields"]["applicable_conditions"] = statement("缺证据")
    assert run(body, reply, offers=levels()).user_scope.uncertainty is not None
    del reply["policies"][0]["fields"]["applicable_conditions"]
    assert run(body, reply, offers=levels()).user_scope.uncertainty is None


# ---------- 9. 原因与提醒用固定文案，登记值不得明文出现 ----------

def test_condition_reason_does_not_echo_model_text():
    secret = "合成登记值片段"
    body, reply = scenario("赠送时长", applicable_conditions=field([f"限{secret}营业厅"], f"限{secret}营业厅"))
    draft = run(body, reply, offers=levels())
    assert secret not in draft.user_scope.uncertainty.reason
    assert not any(secret in hint for hint in draft.hints)
    assert secret not in card_text(body, reply, sensitive_values=[secret])


# ---------- 10～12. 顺手修 ----------

def test_penalty_omission_is_listed_as_adjustment():
    body, reply = scenario("赠送时长")
    del reply["policies"][0]["fields"]["penalty_days"]
    draft = run(body, reply, offers=levels())
    assert "罚停天数原文未写，按留空处理" in draft.hints


def test_twin_platform_alias_is_never_adopted(tmp_path):
    aliases = write_aliases(tmp_path, alias_document([alias_entry("xb gold", "XB_Gold", twin=True)]))
    assert aliases.lookup(NUMBER, "XB Gold") is None
    entry = alias_entry("g1", "XB_Gold")
    del entry["catalog_twin_platform"]
    aliases = write_aliases(tmp_path, alias_document([entry]))
    assert aliases.lookup(NUMBER, "g1") is None


def test_company_ids_must_be_pinned(tmp_path, caplog):
    data = alias_document([alias_entry("g1", "XB_Gold")])
    aliases = write_aliases(tmp_path, data)
    assert aliases.lookup(NUMBER, "g1") == "XB_Gold"
    pins = tmp_path / "pins" / "060-packages.sha256"
    ids = hashlib.sha256((tmp_path / "company-ids.tsv").read_bytes()).hexdigest()
    pins.write_text(pins.read_text(encoding="utf-8") + f"{ids}  company-ids.tsv\n", encoding="utf-8")
    pinned = load_package_aliases(tmp_path / "aliases.json", tmp_path / "company-ids.tsv", pins_file=pins)
    assert pinned.lookup(NUMBER, "g1") == "XB_Gold"
    pins.write_text(f"{hashlib.sha256(data).hexdigest()}  aliases.json\n", encoding="utf-8")
    caplog.set_level(logging.WARNING)
    unpinned = load_package_aliases(tmp_path / "aliases.json", tmp_path / "company-ids.tsv", pins_file=pins)
    assert unpinned.lookup(NUMBER, "g1") is None
    assert any("公司编号对照表" in record.getMessage() for record in caplog.records)


def test_env_example_mentions_pins_file():
    assert "PACKAGE_PINS_FILE" in (ROOT / ".env.example").read_text(encoding="utf-8")


# ---------- 14～15. 生成脚本 ----------

def _script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _offers_csv(path):
    header = ("record_type,company_id,company_name,offer_id,offer_name,offer_type,is_synchronized,parent_offer_id,"
              "offer_level_type,offer_level,status,sale_start_date,sale_end_date\n")
    path.write_text(header + "OFFER,0001,占位公司甲,b1,XA_Gold,基本,否,,XA,1,在售,2000-01-01,2100-01-01\n",
                    encoding="utf-8")
    return path


def test_benefit_catalog_keeps_existing_tariffs(tmp_path, monkeypatch):
    module = _script("gen_benefit_catalog")
    out = tmp_path / "out"
    out.mkdir()
    tariff = {"base_package": "XA_Gold", "price_plan": "合成计划", "unit": "合成单元", "version": "v1",
              "amount": 10, "valid_from": "2000-01-01"}
    (out / "benefit-catalog.json").write_text(json.dumps({"tariffs": [tariff], "package_names": []}), encoding="utf-8")
    source = _offers_csv(tmp_path / "boss_dvb_offer_level_20990101.csv")
    monkeypatch.setattr("sys.argv", ["x", "--source", str(source), "--out", str(out), "--pins", str(tmp_path / "none")])
    assert module.main() == 0
    written = json.loads((out / "benefit-catalog.json").read_text(encoding="utf-8"))
    assert written["tariffs"] == [tariff] and written["package_names"] == ["XA_Gold"]


def test_companies_write_is_atomic(tmp_path, monkeypatch):
    module = _script("gen_companies")
    dump = {"company": {"rows": [{"rowid": "R1", "n": "0001", "name": "占位公司甲", "local": "赞比亚",
                                  "group": "1", "status": "1"}]}}
    source = tmp_path / "dump.json"
    source.write_text(json.dumps(dump, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "out"
    args = ["x", "--source", str(source), "--out", str(out), "--pins", str(tmp_path / "none"),
            "--field-number", "n", "--field-name", "name", "--field-local", "local",
            "--field-group", "group", "--field-status", "status"]
    monkeypatch.setattr("sys.argv", args)
    monkeypatch.setattr(module, "loaded_count", lambda path: 0)
    with pytest.raises(SystemExit):
        module.main()
    assert not (out / "companies.tsv").exists() and not (out / "company-ids.tsv").exists()
    assert not list(out.glob("*.tmp*")) if out.exists() else True
    monkeypatch.undo()
    monkeypatch.setattr("sys.argv", args)
    assert module.main() == 0
    assert (out / "companies.tsv").exists() and not list(out.glob("*.tmp*"))
