"""#221 S-1-6 解析侧可建率规则（G623、Q1～Q5）。全部为合成文本与合成销售品。"""

import hashlib
import json
import logging

import pytest

from qianshu import parse
from qianshu.parse.benefits import UPGRADE_GIFT_HINT, BenefitCatalog
from qianshu.parse.conditions import CONDITION_REASON
from qianshu.parse.package_aliases import PINS_KEY, PackageAliases, load_package_aliases, pin_status, read_pins
from qianshu.parse.package_levels import decode_package_levels
from qianshu.parse.protocol import StatementStatus
from tests.parse.test_benefits import CATALOG, COMPANIES, TODAY, field, scenario
from tests.protocol_fixtures import quote, statement

NUMBER = "0001"
COMPANY = "占位公司甲"
ROWS_HINT = "节目包按申请所列 {} 行，提交前请核对是否需补行"


def levels(*names):
    """每个名字一组：在售基本包 + 同步 _copy 附属包。"""
    fields = ("record_type company_id company_name offer_id offer_name offer_type is_synchronized parent_offer_id "
              "offer_level_type offer_level status sale_start_date sale_end_date").split()
    lines = [",".join(fields)]
    for index, name in enumerate(names, 1):
        platform = name.split("_")[0]
        base = ["OFFER", NUMBER, COMPANY, f"b{index}", name, "基本", "否", "", platform, str(index), "在售",
                "2000-01-01", "2100-01-01"]
        copy = ["OFFER", NUMBER, COMPANY, f"c{index}", name + "_copy", "附属", "是", f"b{index}", platform,
                str(index), "在售", "2000-01-01", "2100-01-01"]
        lines += [",".join(base), ",".join(copy)]
    return decode_package_levels(("\n".join(lines) + "\n").encode())


def run(body, reply, *, offers, aliases=None, catalog=CATALOG):
    draft, = parse.parse_application(
        body, model=lambda **_: json.dumps(reply), companies_file=COMPANIES, benefit_catalog=catalog,
        package_levels=offers, package_aliases=aliases or PackageAliases(), today=TODAY)
    return draft


def package_case(kind, pairs, evidence):
    return scenario(kind, packages=field([dict(current_package=c, gift_package=g) for c, g in pairs], *evidence))


def alias_document(entries, schema="qianshu-pkg-aliases/3"):
    return json.dumps({"schema": schema, "companies": {"CID-1": entries}}).encode()


def alias_entry(alias, package, *, docs=3, conflict=False, twin=False):
    return {"alias": alias, "package_name": package, "evidence_count": 9, "distinct_docs": docs,
            "months": 2, "conflict": conflict, "catalog_twin_platform": twin}


def write_aliases(tmp_path, data, *, pin="match", ids=True):
    """pin：match 登记一致；mismatch 登记别的值；unregistered 登记文件里没有这个文件；missing 无登记文件。"""
    path = tmp_path / "aliases.json"
    path.write_bytes(data)
    ids_path = tmp_path / "company-ids.tsv"
    ids_path.write_text(f"公司内部编号\t公司ID\n{NUMBER}\tCID-1\n", encoding="utf-8")
    ids_pin = f"{hashlib.sha256(ids_path.read_bytes()).hexdigest()}  company-ids.tsv\n"
    pins = tmp_path / "pins" / "060-packages.sha256"
    pins.parent.mkdir(exist_ok=True)
    digest = {"match": hashlib.sha256(data).hexdigest(), "mismatch": "0" * 64}.get(pin)
    if pin != "missing":
        pins.write_text((f"{digest}  aliases.json\n" if digest else f"{'1' * 64}  extra_rows.json\n") + ids_pin,
                        encoding="utf-8")
    env = tmp_path / ".env"
    env.write_text(f"{PINS_KEY}={pins}\n", encoding="utf-8")
    return load_package_aliases(path, tmp_path / "company-ids.tsv" if ids else None, env_file=env)


# ---------- G623 罚停天数 ----------

@pytest.mark.parametrize("shape", ["omitted", "null", "unwritten_short"])
def test_penalty_days_omission_is_unwritten_and_not_blocking(shape):
    body, reply = scenario("赠送时长", user_scope=field("罚停3个月用户", "适用罚停3个月用户"))
    fields = reply["policies"][0]["fields"]
    if shape == "omitted":
        del fields["penalty_days"]
    elif shape == "null":
        fields["penalty_days"] = None
    else:
        fields["penalty_days"] = {"status": "原文未写", "reason_code": "x"}
    draft = run(body, reply, offers=levels())
    assert draft.penalty_days.value is None and draft.penalty_days.uncertainty is None
    assert draft.field_results["penalty_days"].statement.status is StatementStatus.UNWRITTEN
    assert "penalty_days" not in draft.uncertain_fields()


def test_penalty_days_reported_ambiguity_still_blocks():
    body, reply = scenario("赠送时长")
    reply["policies"][0]["fields"]["penalty_days"] = statement("歧义")
    draft = run(body, reply, offers=levels())
    assert draft.penalty_days.uncertainty is not None


def test_penalty_days_reported_value_is_kept():
    body, reply = scenario("赠送时长", penalty_days=field({"quantity": 7, "unit": "天"}, "罚停七天后不享受"))
    draft = run(body, reply, offers=levels())
    assert draft.penalty_days.value == 7


# ---------- Q1 节目包 ----------

def test_package_name_normalized_case_space_hyphen():
    body, reply = package_case("赠送时长", [("xa-gold", None)], ["当前 xa-gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XA_Silver"))
    assert [(row.current_package, row.gift_package) for row in draft.packages.value] == [("XA_Gold", "XA_Gold_copy")]
    assert ROWS_HINT.format(1) in draft.hints
    assert "包名 xa-gold 按销售品表归一取 XA_Gold" in draft.hints


def test_package_evidence_tolerates_case_only():
    body, reply = package_case("赠送时长", [("XA Gold", None)], ["当前 xa gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold"))
    assert draft.packages.value[0].current_package == "XA_Gold"


def test_package_evidence_rejects_added_prefix():
    body, reply = package_case("赠送时长", [("XA Gold", None)], ["当前 gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold"))
    assert draft.packages.value is None and draft.packages.uncertainty


def test_unprefixed_name_needs_unique_offer_in_company():
    body, reply = package_case("赠送时长", [("Gold", None)], ["当前 Gold 包用户"])
    assert run(body, reply, offers=levels("XA_Gold", "XA_Silver")).packages.value[0].current_package == "XA_Gold"
    ambiguous = run(body, reply, offers=levels("XA_Gold", "XB_Gold"))
    assert ambiguous.packages.value is None and ambiguous.packages.uncertainty


def test_exact_name_needs_no_adjustment():
    body, reply = package_case("赠送时长", [("XA_Gold", None)], ["当前 XA_Gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold"))
    assert draft.packages.value[0].current_package == "XA_Gold"
    assert not any("节目包按申请所列" in hint for hint in draft.hints)


def test_any_unresolved_row_blocks_all_rows_and_no_rows_are_added():
    body, reply = package_case("赠送时长", [("Gold", None), ("Bronze", None)], ["Gold 与 Bronze 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XA_Bronze", "XB_Bronze"))
    assert draft.packages.value is None and draft.packages.uncertainty
    body, reply = package_case("赠送时长", [("Gold", None)], ["Gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XA_Bronze"))
    assert len(draft.packages.value) == 1


def test_upgrade_rows_need_unique_target_and_copy():
    body, reply = package_case("升级权益", [("xa gold", "xa silver")], ["xa gold 包用户升 xa silver"])
    draft = run(body, reply, offers=levels("XA_Gold", "XA_Silver"))
    assert [(row.current_package, row.gift_package) for row in draft.packages.value] == [
        ("XA_Gold", "XA_Silver_copy")]


def test_alias_v3_resolves_unmatched_short_name(tmp_path):
    # 别名只用于归一与剥一段前缀都无命中的简称；当前已有多个候选时不用别名解歧义（见 test_buildable_fixes）。
    aliases = write_aliases(tmp_path, alias_document([alias_entry("G1", "XB_Gold")]))
    body, reply = package_case("赠送时长", [("g1", None)], ["g1 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold"), aliases=aliases)
    assert draft.packages.value[0].current_package == "XB_Gold"
    assert "简称 g1 按别名表取 XB_Gold" in draft.hints and ROWS_HINT.format(1) in draft.hints


@pytest.mark.parametrize("case", ["one_doc", "schema_v1", "schema_v2", "conflict", "twin_platform",
                                  "sha_mismatch", "unregistered", "pins_missing", "unknown_schema"])
def test_alias_not_adopted(tmp_path, case, caplog):
    entry = alias_entry("Gold", "XB_Gold", docs=1 if case == "one_doc" else 3, conflict=case == "conflict",
                        twin=case == "twin_platform")
    schema = {"schema_v1": "qianshu-pkg-aliases/1", "schema_v2": "qianshu-pkg-aliases/2",
              "unknown_schema": "other/3"}.get(case, "qianshu-pkg-aliases/3")
    data = alias_document([entry], schema)
    caplog.set_level(logging.INFO)
    pin = {"sha_mismatch": "mismatch", "unregistered": "unregistered", "pins_missing": "missing"}.get(case, "match")
    aliases = write_aliases(tmp_path, data, pin=pin)
    assert aliases.by_company == {}
    if case in ("schema_v1", "schema_v2", "sha_mismatch", "unregistered", "pins_missing", "unknown_schema"):
        assert any("别名表" in record.getMessage() and record.levelno >= logging.WARNING for record in caplog.records)
    body, reply = package_case("赠送时长", [("GOLD", None)], ["GOLD 包用户"])
    # 退回只做归一匹配：两个平台都有 Gold，仍待核。
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold"), aliases=aliases)
    assert draft.packages.value is None and draft.packages.uncertainty
    # 归一能唯一命中时照常采用。
    assert run(body, reply, offers=levels("XA_Gold"), aliases=aliases).packages.value[0].current_package == "XA_Gold"


def test_alias_with_platform_prefix_and_no_twin_is_adopted(tmp_path):
    # 带孪生平台标记的条目一律不采用（审核修复 11，见 test_buildable_fixes）。
    aliases = write_aliases(tmp_path, alias_document([alias_entry("xb gold", "XB_Gold")]))
    assert aliases.lookup(NUMBER, "XB  Gold") == "XB_Gold"


def test_alias_schema_v4_is_accepted(tmp_path):
    aliases = write_aliases(tmp_path, alias_document([alias_entry("gold", "XB_Gold")], "qianshu-pkg-aliases/4"))
    assert aliases.lookup(NUMBER, "Gold") == "XB_Gold"


def test_missing_alias_file_falls_back(tmp_path):
    assert load_package_aliases(tmp_path / "none.json", env_file=tmp_path / ".env").by_company == {}


def test_pin_status_reports_each_outcome(tmp_path):
    target = tmp_path / "aliases.json"
    target.write_bytes(b"{}")
    good = hashlib.sha256(b"{}").hexdigest()
    pins = tmp_path / "pins.sha256"
    pins.write_text(f"{good}  some/dir/aliases.json\n", encoding="utf-8")
    assert pin_status(target, read_pins(pins)) == "一致"
    pins.write_text(f"{'0' * 64}  aliases.json\n", encoding="utf-8")
    assert pin_status(target, read_pins(pins)) == "不符"
    assert pin_status(tmp_path / "other.json", read_pins(pins)) == "未登记"
    assert pin_status(target, read_pins(tmp_path / "none")) == "登记文件缺失"
    pins.write_text("不是登记格式\n", encoding="utf-8")
    assert read_pins(pins) is None


def test_alias_only_applies_to_current_package_position(tmp_path):
    aliases = write_aliases(tmp_path, alias_document([alias_entry("g1", "XB_Gold")]))
    # 当前包位置：按别名取包。
    body, reply = package_case("升级权益", [("g1", "XB_Silver")], ["g1 包用户升 XB_Silver"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XB_Silver"), aliases=aliases)
    assert [(r.current_package, r.gift_package) for r in draft.packages.value] == [("XB_Gold", "XB_Silver_copy")]
    # 升级目标位置：别名不适用，待核。
    body, reply = package_case("升级权益", [("XB_Silver", "g1")], ["XB_Silver 包用户升 g1"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XB_Silver"), aliases=aliases)
    assert draft.packages.value is None and draft.packages.uncertainty


def test_alias_disagreeing_with_unique_normalized_hit_blocks(tmp_path):
    aliases = write_aliases(tmp_path, alias_document([alias_entry("gold", "XA_Silver")]))
    body, reply = package_case("赠送时长", [("Gold", None)], ["Gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XA_Silver"), aliases=aliases)
    assert draft.packages.value is None and draft.packages.uncertainty


def test_alias_is_per_company(tmp_path):
    data = json.dumps({"schema": "qianshu-pkg-aliases/3",
                       "companies": {"CID-OTHER": [alias_entry("gold", "XB_Gold")]}}).encode()
    aliases = write_aliases(tmp_path, data)
    body, reply = package_case("赠送时长", [("Gold", None)], ["Gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold"), aliases=aliases)
    assert draft.packages.value is None


# ---------- Q2 政策名称 ----------

def name_case(name, tag):
    fields = {"user_tags": field([tag], tag)}
    if name:
        fields["policy_name"] = field(name, name)
    return scenario("赠送时长", **fields)


@pytest.mark.parametrize("name", ["某国休眠用户促销活动申请", "Dormant users batch", None])
def test_title_or_missing_name_takes_tag_without_image_suffix(name):
    body, reply = name_case(name, "XX_DORMANT_30D_image")
    draft = run(body, reply, offers=levels())
    assert draft.policy_name.value == "XX_DORMANT_30D"
    assert "政策名取自标签" in draft.hints


def test_explicit_english_name_conflicting_with_tag_stays_pending():
    body, reply = name_case("XX_OTHER_NAME", "XX_DORMANT_30D_image")
    draft = run(body, reply, offers=levels())
    assert draft.policy_name.value is None and draft.policy_name.uncertainty


@pytest.mark.parametrize("name", ["XX_DORMANT_30D", "XX_DORMANT_30D_image"])
def test_explicit_name_equal_to_tag_or_its_base_is_kept(name):
    body, reply = name_case(name, "XX_DORMANT_30D_image")
    draft = run(body, reply, offers=levels())
    assert draft.policy_name.value == name and "政策名取自标签" not in draft.hints


# ---------- Q3 升级权益赠送天数 ----------

def test_upgrade_gift_days_unwritten_stays_pending():
    body, reply = scenario("升级权益")
    reply["policies"][0]["fields"]["gift_days"] = statement("原文未写")
    draft = run(body, reply, offers=levels())
    assert draft.gift_days.value is None and draft.gift_days.uncertainty


@pytest.mark.parametrize(("kind", "gift", "ok"), [("升级权益", 30, True), ("升级权益", 7, False),
                                                  ("赠送时长", 30, False)])
def test_upgrade_covering_whole_recharge_period(kind, gift, ok):
    body, reply = scenario(kind)
    if kind == "升级权益":
        # 原条款写明「送七天」时覆盖写法冲突（审核修复 6），换成未写赠送时长的合成条款。
        terms = "充一个月占位甲包，升级看占位乙包"
        body, reply = scenario(kind, benefit_type=field(kind, terms), recharge_days=field(30, terms),
                               gift_days=field(7, terms),
                               packages=field([{"current_package": "占位甲包", "gift_package": "占位乙包"}],
                                              "① 占位甲包", terms))
    finding = reply["policies"][0]["fields"]["gift_days"]
    sentence = "升级覆盖整个充值期"
    body = body + "\n" + sentence
    finding.update(reason_code="upgrade_covers_recharge", value={"quantity": gift, "unit": "天"},
                   evidence=[*finding["evidence"], quote(body, sentence)])
    draft = run(body, reply, offers=levels())
    if ok:
        assert draft.gift_days.value == 30 and UPGRADE_GIFT_HINT in draft.hints
    else:
        assert draft.gift_days.uncertainty is not None and UPGRADE_GIFT_HINT not in draft.hints


# ---------- Q5 适用条件 ----------

@pytest.mark.parametrize("phrase", ["当天罚停", "罚停开通", "仅限在线", "在线状态", "指定渠道充值", "充值渠道", "接入规格"])
def test_condition_phrase_blocks_scope(phrase):
    body, reply = scenario("赠送时长", user_scope=field("占位用户", f"适用占位用户，{phrase}"))
    draft = run(body, reply, offers=levels())
    assert draft.user_scope.uncertainty is not None
    assert draft.user_scope.uncertainty.reason == f"{CONDITION_REASON}（命中：{phrase}）"


@pytest.mark.parametrize("text", ["罚停3个月用户", "罚停1-3个月的在线用户", "即将罚停用户"])
def test_population_description_is_not_a_condition(text):
    body, reply = scenario("赠送时长", user_scope=field("占位用户", f"适用{text}"))
    draft = run(body, reply, offers=levels())
    assert draft.user_scope.uncertainty is None


def test_model_reported_condition_blocks_and_unwritten_does_not():
    body, reply = scenario("赠送时长", applicable_conditions=field(["限指定营业厅"], "限指定营业厅"))
    draft = run(body, reply, offers=levels())
    # 原因用固定文案，不回显模型短语（审核修复 9）。
    assert draft.user_scope.uncertainty.reason == f"{CONDITION_REASON}（模型另报适用条件，请看原文引文）"
    body, reply = scenario("赠送时长")
    assert run(body, reply, offers=levels()).user_scope.uncertainty is None


# ---------- 到期目标包受信表归一 ----------

def test_after_offer_package_normalized_against_catalog():
    body, reply = scenario("升级权益", after_offer=field("指定节目包", "到期转 xa-gold"),
                           after_offer_package=field("xa-gold", "到期转 xa-gold"))
    catalog = BenefitCatalog(package_names=("XA_Gold", "XA_Silver"))
    draft = run(body, reply, offers=levels(), catalog=catalog)
    assert draft.after_offer_package.value == "XA_Gold"
    assert "到期目标包 xa-gold 按受信表归一取 XA_Gold" in draft.hints
    ambiguous = BenefitCatalog(package_names=("XA_Gold", "xa gold"))
    assert run(body, reply, offers=levels(), catalog=ambiguous).after_offer_package.uncertainty is not None


def test_levels_fixture_is_valid():
    assert len(levels("XA_Gold").offers) == 2


# ---------- #225 规则 5、9：并列平台与档位写法 ----------

@pytest.mark.parametrize("written", ["XA/XB Gold", "XB & XA gold", "XA、XB Gold", "XA 和 XB Gold"])
def test_parallel_platforms_expand_and_each_must_resolve(written):
    body, reply = package_case("赠送时长", [(written, None)], [f"{written} 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold"))
    assert sorted(r.current_package for r in draft.packages.value) == ["XA_Gold", "XB_Gold"]
    assert ROWS_HINT.format(2) in draft.hints
    assert any(hint.startswith(f"包名 {written} 按并列平台展开为") for hint in draft.hints)
    missing = run(body, reply, offers=levels("XA_Gold", "XB_Silver"))
    assert missing.packages.value is None and missing.packages.uncertainty


def test_parallel_upgrade_pairs_per_platform():
    body, reply = package_case("升级权益", [("XA/XB Gold", "XA/XB Silver")], ["XA/XB Gold 升 XA/XB Silver"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold", "XA_Silver", "XB_Silver"))
    assert [(r.current_package, r.gift_package) for r in draft.packages.value] == [
        ("XA_Gold", "XA_Silver_copy"), ("XB_Gold", "XB_Silver_copy")]


def test_unknown_parallel_prefix_is_not_expanded():
    body, reply = package_case("赠送时长", [("QQ/ZZ Gold", None)], ["QQ/ZZ Gold 包用户"])
    draft = run(body, reply, offers=levels("XA_Gold", "XB_Gold"))
    assert draft.packages.value is None and draft.packages.uncertainty


@pytest.mark.parametrize("written", ["高包", "中低包", "所有套餐", "All Packages"])
def test_tier_wording_needs_applicant(written):
    body, reply = package_case("升级权益", [("XA_Gold", written)], [f"XA_Gold 用户升{written}"])
    draft = run(body, reply, offers=levels("XA_Gold", "XA_Silver"))
    assert draft.packages.value is None
    assert draft.packages.uncertainty.reason == "节目包档位写法需申请人确认。"
