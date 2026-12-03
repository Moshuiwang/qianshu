"""多行节目包与 R6。同一政策的所有行均通过后才投影。"""

from collections.abc import Callable, Sequence
from dataclasses import replace
import re
from datetime import UTC, date, datetime

from qianshu.draft import PackageRow

from .companies import CompanyRules
from .evidence import accept, issue, verified_value
from .package_aliases import PackageAliases, normalize_package_name
from .package_levels import Offer, PackageLevels, copy_for, unique_offer
from .protocol import Evidence, FieldResult, RequestedPackage, RequestedTier, ValueSource


def _quoted_name(name: str, quotes: Sequence[Evidence]) -> bool:
    """包名须出现在引文里；只容大小写、空格、下划线与连字符的差别（Q1 归一），不容补写前缀。"""
    if not name or name.strip() != name:
        return False
    key = normalize_package_name(name)
    return any(name in quote.text or (key and key in normalize_package_name(quote.text)) for quote in quotes)


class _PendingRows(list[RequestedPackage]):
    """保持原声明的行与序列化内容，附上待核投影所用的引文。"""

    def __init__(self, rows: Sequence[RequestedPackage], quotes: Sequence[Evidence]):
        super().__init__(rows)
        self.quotes = quotes

    def display(self) -> list[dict[str, str]]:
        shown = []
        for index, row in enumerate(self, 1):
            names = {
                role: name for role, name in (("当前包", row.current_package), ("活动期受赠包", row.gift_package))
                if name is not None and _quoted_name(name, self.quotes)
            }
            if names:
                shown.append({"节目包行": str(index), **names, "状态": "未查表、不可建单"})
        return shown


def _unlooked_up(result: FieldResult) -> FieldResult:
    statement = result.statement
    # 字段用已定位的引文；独立候选还会在投影时分别通过 verified_quote。
    value = _PendingRows(statement.value, result.evidence) if statement.value is not None else None
    candidates = [candidate.model_copy(update={"value": _PendingRows(candidate.value, candidate.evidence)})
                  for candidate in statement.candidates]
    return replace(result, statement=statement.model_copy(update={"value": value, "candidates": candidates}))


def package_rows(value: list[RequestedPackage]) -> list[PackageRow] | list[dict[str, str]] | None:
    if isinstance(value, _PendingRows):
        return value.display() or None
    if not value:
        return None
    rows = []
    for row in value:
        if any(not name or name.strip() != name for name in (row.current_package, row.gift_package)
               if name is not None):
            return None
        rows.append(PackageRow(current_package=row.current_package, gift_package=row.gift_package))
    return rows


def _candidates(rows: tuple[Offer, ...], tiers: list[RequestedTier], day: date) -> tuple[str, ...]:
    candidates = []
    for tier in tiers:
        eligible = [row for row in rows if row.active(day) and row.level is not None and row.kind == "基本"
                    and (tier.platform is None or tier.platform == row.platform)
                    and unique_offer(rows, row.name, "基本", day)
                    and (tier.role == "当前包" or copy_for(rows, row, day))]
        for platform in sorted({row.platform for row in eligible}):
            group = sorted((row for row in eligible if row.platform == platform), key=lambda row: row.level)
            # 档位只影响展示顺序，保留组内所有可核对的候选。
            if tier.tier in {"高", "最高"}:
                group.reverse()
            elif tier.tier == "中":
                midpoint = (len(group) - 1) / 2
                group = [row for _, row in sorted(enumerate(group), key=lambda item: abs(item[0] - midpoint))]
            candidates.extend(f"{tier.role} · {tier.tier}档 · {row.platform} 级别 {row.level} · {row.name}"
                              for row in group)
    return tuple(dict.fromkeys(candidates))


ROWS_HINT = "节目包按申请所列 {count} 行，提交前请核对是否需补行"
EXPANDED_HINT = "包名 {raw} 按并列平台展开为 {names}"
# #225 规则 9：档位、泛指写法不指向具体包，须申请人确认。
TIER_WORDS = ("中高包", "中低包", "最高包", "最低包", "低包", "中包", "高包", "所有包", "全部包", "所有套餐",
              "全部套餐", "所有节目包", "全部节目包", "所有基本包", "全部基本包", "全包", "任意包", "任何包",
              "all_packages", "all_bouquets", "any_package")
_PARALLEL = re.compile(r"^\s*([A-Za-z]+(?:\s*(?:/|&|、|和|and|,|，|\+)\s*[A-Za-z]+)+)[\s_\-]*(\S.*)$")
_PLATFORM_SPLIT = re.compile(r"\s*(?:/|&|、|和|and|,|，|\+)\s*")


def tier_wording(name: str | None) -> bool:
    key = normalize_package_name(name or "")
    return any(word in key for word in TIER_WORDS)


def expand_platforms(name: str, rows: tuple[Offer, ...]) -> list[str] | None:
    """「DTT/DTH 某包」类并列平台写法展开成每个平台一个名字（#225 规则 5）。
    平台以本公司销售品名的首段为准，不用全局平台表；不是并列写法时返回 None。"""
    match = _PARALLEL.match(name)
    if match is None:
        return None
    prefixes = {row.name.split("_", 1)[0].casefold() for row in rows if "_" in row.name}
    platforms = [token for token in _PLATFORM_SPLIT.split(match.group(1)) if token]
    if len(platforms) < 2 or any(token.casefold() not in prefixes for token in platforms):
        return None
    return [f"{token} {match.group(2).strip()}" for token in platforms]
ALIAS_HINT = "简称 {raw} 按别名表取 {name}"
NORMALIZED_HINT = "包名 {raw} 按销售品表归一取 {name}"


def resolve_offer(rows: tuple[Offer, ...], name: str, kind: str, day: date, *,
                  aliases: PackageAliases | None = None, number: str | None = None) -> tuple[Offer | None, str]:
    """按逐字名、归一名、别名表依次唯一查实。返回 (销售品, 方式)，方式为 exact / normalized / alias。

    归一名先按完整名比；完整名无命中时（申请未写平台等前缀），只在同公司在售同类包里按名称尾段唯一命中。
    别名表只按本公司查，与归一结果不一致时不采用任何一方。
    """
    exact = unique_offer(rows, name, kind, day)
    if exact is not None:
        return exact, "exact"
    key = normalize_package_name(name)
    if not key:
        return None, "none"
    active = [row for row in rows if row.active(day) and row.kind == kind
              and unique_offer(rows, row.name, kind, day) is row]
    matches = [row for row in active if normalize_package_name(row.name) == key]
    if not matches:
        matches = [row for row in active if normalize_package_name(row.name).endswith("_" + key)]
    alias_name = aliases.lookup(number, name) if aliases is not None else None
    alias = unique_offer(rows, alias_name, kind, day) if alias_name else None
    if len(matches) == 1 and (alias is None or alias is matches[0]):
        return matches[0], "normalized"
    if alias is not None and (not matches or alias in matches):
        return alias, "alias"
    return None, "none"


def resolve_packages(results: dict[str, FieldResult], *, levels_snapshot: Callable[[], PackageLevels],
                     rules: CompanyRules, today: date | None, aliases: PackageAliases | None = None,
                     hints: list[str] | None = None) -> tuple[str, ...]:
    result = results["packages"]
    candidates = ()

    def pending(code: str, *, unlooked_up: bool = False) -> tuple[str, ...]:
        cleared = replace(result, value=None, has_value=False, source=None)
        results["packages"] = issue(_unlooked_up(cleared) if unlooked_up else cleared, code)
        return candidates

    tiers = results.get("package_tiers")
    verified_tier = tiers is not None and verified_value(tiers)
    if verified_value(result) and any(tier_wording(name) for row in result.value
                                      for name in (row.current_package, row.gift_package)):
        return pending("package_tier_wording", unlooked_up=True)
    company = results["company"]
    if company.needs_confirmation or not verified_value(results["start_date"]):
        return pending("package_lookup_pending", unlooked_up=True)
    benefit = results["benefit_type"]
    if not verified_value(benefit):
        return pending("package_benefit_pending", unlooked_up=True)
    if not verified_value(result) and not verified_tier:
        results["packages"] = _unlooked_up(result)
        return ()
    numbers = {row.internal_number for row in (rules.table or {}).get(results["country"].value, {}).values()
               if row.display_name == company.value}
    if len(numbers) != 1 or None in numbers:
        return pending("package_lookup_pending", unlooked_up=True)
    number = numbers.pop()
    rows = levels_snapshot().for_company(company.value, number)
    day = date.fromisoformat(results["start_date"].value)
    day = max(today or datetime.now(UTC).date(), day)
    candidates = _candidates(rows, tiers.value, day) if verified_tier else ()
    if not verified_value(result):
        return pending("package_tier_pending", unlooked_up=True)
    for row in result.value:
        if not _quoted_name(row.current_package, result.evidence):
            return pending("package_name_missing_evidence", unlooked_up=True)
        if (benefit.value in ("升级权益", "特价优惠") and row.gift_package is not None
                and not _quoted_name(row.gift_package, result.evidence)):
            return pending("package_name_missing_evidence", unlooked_up=True)
    selected = []
    seen = set()
    adjusted: list[str] = []

    def lookup(raw: str, *, current: bool) -> Offer | None:
        # 别名只说明简称指哪个包，不说明它在申请里的位置：只在「当前节目包」位置按别名表取包（#225）。
        offer, how = resolve_offer(rows, raw, "基本", day, aliases=aliases if current else None, number=number)
        if offer is not None and how != "exact":
            adjusted.append((ALIAS_HINT if how == "alias" else NORMALIZED_HINT).format(raw=raw, name=offer.name))
        return offer

    def expanded(row: RequestedPackage) -> list[tuple[str, str | None]] | None:
        currents = expand_platforms(row.current_package, rows)
        if currents is None:
            return [(row.current_package, row.gift_package)]
        gifts = expand_platforms(row.gift_package, rows) if row.gift_package is not None else None
        if gifts is not None and len(gifts) != len(currents):
            return None
        return [(name, gifts[index] if gifts is not None else row.gift_package)
                for index, name in enumerate(currents)]

    for row in result.value:
        pairs = expanded(row)
        if pairs is None:
            return pending("package_lookup_pending")
        resolved = []
        for current_name, gift_name in pairs:
            current = lookup(current_name, current=True)
            if current is None or current.id in seen:
                # 并列平台的每个平台都须唯一查实，任一查不实整条待核。
                return pending("package_lookup_pending")
            seen.add(current.id)
            resolved.append(current.name)
            if benefit.value == "赠送时长":
                base = current
                same = (None, current_name, row.current_package, base.name, base.name + "_copy")
                if gift_name not in same and normalize_package_name(gift_name) not in {
                        normalize_package_name(name) for name in same[1:]}:
                    if lookup(gift_name, current=False) is not base:
                        return pending("gift_package_conflict")
            else:
                if gift_name is None:
                    return pending("gift_package_required")
                base = lookup(gift_name, current=False)
            gift = copy_for(rows, base, day) if base else None
            if gift is None:
                return pending("package_copy_pending")
            selected.append(PackageRow(current_package=current.name, gift_package=gift.name))
        if len(pairs) > 1:
            adjusted.append(EXPANDED_HINT.format(raw=row.current_package, names="、".join(resolved)))
    results["packages"] = accept(result, selected, ValueSource.LOOKUP, rule="6.2.R6",
                                 inputs=("benefit_type", "company", "start_date", "packages"))
    if adjusted and hints is not None:
        # 不自动补行：按申请所列行建单，提醒提交前核对。
        hints.extend([ROWS_HINT.format(count=len(selected)), *dict.fromkeys(adjusted)])
    return candidates
