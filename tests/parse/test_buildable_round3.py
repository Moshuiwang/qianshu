"""#221 S-1-6 第三轮（收敛轮）修复：一律最保守，拿不准即待核。全部为合成文本与合成销售品。"""

import logging

import pytest

from qianshu.parse.package_aliases import load_package_aliases
from tests.parse.test_benefits import field, scenario
from tests.parse.test_buildable_fixes import _shift, pairs_of, pending
from tests.parse.test_buildable_rules import (
    NUMBER, alias_document, alias_entry, levels, package_case, run, write_aliases,
)
from tests.protocol_fixtures import quote, statement


# ---------- 1. 跨平台一律待核 ----------

def test_explicit_cross_platform_gift_is_pending():
    body, reply = package_case("升级权益", [("XB_Gold", "XA_Silver")], ["XB_Gold 升 XA_Silver"])
    assert pending(run(body, reply, offers=levels("XB_Gold", "XA_Silver")))


# ---------- 2. 平台完整性看原文整行 ----------

def test_parallel_platforms_in_quote_line_must_all_be_covered():
    line = "XA/XB Gold 升 XA/XB Silver"
    body, reply = scenario(
        "升级权益", user_scope=field("占位用户", "适用占位用户", line),
        packages=field([dict(current_package="XB Gold", gift_package="XB Silver")], "XB Gold", "XB Silver"))
    assert pending(run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XA_Silver", "XB_Silver")))


def test_full_parallel_rows_still_resolve():
    body, reply = package_case("升级权益", [("XA/XB Gold", "XA/XB Silver")], ["XA/XB Gold 升 XA/XB Silver"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XA_Silver", "XB_Silver"))
    assert sorted(pairs_of(draft)) == [("XA_Gold", "XA_Silver_copy"), ("XB_Gold", "XB_Silver_copy")]


# ---------- 3. 别名目标不在售按冲突 ----------

def test_alias_target_not_on_sale_conflicts_with_unique_hit(tmp_path):
    aliases = write_aliases(tmp_path, alias_document([alias_entry("gold", "XB_Gold")]))
    body, reply = package_case("赠送时长", [("Gold", None)], ["Gold 包用户"])
    assert pending(run(body, reply, offers=levels("XA_Gold"), aliases=aliases))


# ---------- 4. 任何档位声明整项待核 ----------

def test_any_tier_declaration_blocks_packages():
    body, reply = package_case("赠送时长", [("XA_Gold", None)], ["XA_Gold 包用户，高档包用户也可参加"])
    reply["policies"][0]["fields"]["package_tiers"] = statement(
        "确定", value=[dict(role="当前包", tier="高")], evidence=[quote(body, "高档包用户也可参加")])
    assert pending(run(body, reply, offers=levels("XA_Gold")))


# ---------- 5. 升级覆盖白名单 ----------

TERMS = "充一个月占位甲包，升级看占位乙包"


def _upgrade(cover, *, extra=None):
    scope = ["适用占位用户", *([extra] if extra else [])]
    body, reply = scenario(
        "升级权益", benefit_type=field("升级权益", TERMS), recharge_days=field(30, TERMS),
        packages=field([{"current_package": "占位甲包", "gift_package": "占位乙包"}], "① 占位甲包", TERMS),
        gift_days=field({"quantity": 30, "unit": "天"}, TERMS, cover),
        user_scope=field("占位用户", *scope))
    reply["policies"][0]["fields"]["gift_days"]["reason_code"] = "upgrade_covers_recharge"
    return run(body, reply, offers=levels())


def test_negated_cover_wording_is_pending():
    assert _upgrade("升级不覆盖整个充值期").gift_days.uncertainty is not None


def test_other_duration_anywhere_in_policy_is_pending():
    assert _upgrade("升级覆盖整个充值期", extra="本期升级权益仅赠送前七天").gift_days.uncertainty is not None


def test_dates_do_not_count_as_durations():
    draft = _upgrade("升级覆盖整个充值期", extra="2099年1月10日起")
    assert draft.gift_days.value == 30 and draft.gift_days.uncertainty is None


# ---------- 6. 换行不打断短语 ----------

def test_shared_preamble_phrase_split_by_newline():
    body, reply = scenario("赠送时长")
    preamble = "本批活动仅限\n在线用户参加。\n"
    _shift(reply, len(preamble))
    assert run(preamble + body, reply, offers=levels()).user_scope.uncertainty is not None


def test_main_policy_phrase_split_by_newline():
    body, reply = scenario("赠送时长", user_scope=field("占位用户", "适用占位用户", "仅限\n在线用户"))
    assert run(body, reply, offers=levels()).user_scope.uncertainty is not None


# ---------- 7. 对照表缺失整表拒载 ----------

@pytest.mark.parametrize("case", ["missing", "invalid"])
def test_missing_or_invalid_company_ids_rejects_aliases(tmp_path, caplog, case):
    data = alias_document([alias_entry("g1", "XB_Gold")])
    write_aliases(tmp_path, data)
    ids = tmp_path / "company-ids.tsv"
    if case == "missing":
        ids.unlink()
    pins = tmp_path / "pins" / "060-packages.sha256"
    if case == "invalid":
        import hashlib
        ids.write_text("坏表头\n", encoding="utf-8")
        pins.write_text(pins.read_text(encoding="utf-8").splitlines()[0]
                        + f"\n{hashlib.sha256(ids.read_bytes()).hexdigest()}  company-ids.tsv\n", encoding="utf-8")
    caplog.set_level(logging.WARNING)
    aliases = load_package_aliases(tmp_path / "aliases.json", ids, pins_file=pins)
    assert aliases.lookup(NUMBER, "g1") is None and aliases.lookup("CID-1", "g1") is None
    assert any("公司编号对照表" in record.getMessage() for record in caplog.records)
