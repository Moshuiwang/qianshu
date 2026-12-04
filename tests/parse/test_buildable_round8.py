"""#221 S-1-6 窄修（G640）：受赠包与当前包「同平台」按销售品平台字段判定，不看包名前缀。合成数据。"""

from qianshu.parse.package_levels import decode_package_levels
from tests.parse.test_benefits import field, scenario
from tests.parse.test_buildable_fixes import pending
from tests.parse.test_buildable_round5 import HEADER
from tests.parse.test_buildable_rules import run


def table(*rows):
    lines = []
    for index, (name, platform) in enumerate(rows, 1):
        level = index if platform else ""  # 平台字段为空时级别也为空（销售品表约定）
        lines += [f"OFFER,0001,占位公司甲,b{index},{name},基本,否,,{platform},{level},在售,2000-01-01,2100-01-01",
                  f"OFFER,0001,占位公司甲,c{index},{name}_copy,附属,是,b{index},{platform},{level},在售,"
                  "2000-01-01,2100-01-01"]
    return decode_package_levels((HEADER + "\n".join(lines) + "\n").encode())


def upgrade(offers):
    body, reply = scenario(
        "升级权益", packages=field([dict(current_package="Gold", gift_package="Silver")], "Gold 升 Silver"))
    return run(body, reply, offers=offers)


def test_unprefixed_names_on_different_platforms_are_pending():
    # astra r5 第 3 项第二条路径：包名不带前缀，表里 Gold 属 DTT、Silver 属 DTH。
    draft = upgrade(table(("Gold", "DTT"), ("Silver", "DTH")))
    assert pending(draft)
    assert "gift_platform_mismatch" in draft.field_results["packages"].issues


def test_blank_platform_field_is_pending():
    assert pending(upgrade(table(("Gold", "DTH"), ("Silver", ""))))


def test_same_platform_field_resolves():
    draft = upgrade(table(("Gold", "DTH"), ("Silver", "DTH")))
    assert [(r.current_package, r.gift_package) for r in draft.packages.value] == [("Gold", "Silver_copy")]
