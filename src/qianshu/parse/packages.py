"""多行节目包与 R6。同一政策的所有行均通过后才投影。"""

import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime

from qianshu.draft import PackageRow

from .companies import CompanyRules
from .evidence import accept, can_use_absence, issue, verified_value
from .package_aliases import PackageAliases, normalize_package_name
from .package_levels import Offer, PackageLevels, copy_for, unique_offer
from .protocol import Evidence, FieldResult, RequestedPackage, RequestedTier, ValueSource


_NAME_SEPARATORS = " \t_-－—–"
_JOINERS = " \t_-－—–/&、,，+和"


def _name_pattern(name: str) -> re.Pattern[str]:
    """按词界定位完整包名表达式；分隔符之间只容大小写、空格、下划线与连字符的差别。"""
    parts: list[str] = []
    for char in name:
        if char in _NAME_SEPARATORS:
            if parts and parts[-1] != "SEP":
                parts.append("SEP")
        elif char.isalnum():
            parts.append(re.escape(char))
        else:
            parts.append(r"\s*" + re.escape(char) + r"\s*")
    body = "".join(r"[\s_\-－—–]+" if part == "SEP" else part for part in parts)
    return re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.IGNORECASE)


_TRAILING_PARALLEL = re.compile(r"[A-Za-z]+(?:\s*(?:/|&|、|和|and|,|，|\+)\s*[A-Za-z]+)+$")


def _written_platform_before(text: str, prefixes: set[str]) -> bool:
    """名称前紧挨着并列平台写法（不论是否本公司平台），或紧挨着一个本公司平台前缀，
    说明原文写出的平台没进申报的名称。"""
    rest = text.rstrip(_JOINERS)
    if _TRAILING_PARALLEL.search(rest):
        return True
    match = re.search(r"(?<![A-Za-z0-9])([A-Za-z]+)$", rest)
    return bool(match) and match.group(1).casefold() in prefixes


def _quoted_name(name: str, quotes: Sequence[Evidence], prefixes: set[str] | None = None) -> bool:
    """包名须按词界完整出现在引文里（Q1、#225 规则 5）。给了本公司平台前缀时，
    原文在名称前显式写出的平台（含并列写法）必须包含在申报的名称里，否则不算有据。"""
    if not name or name.strip() != name:
        return False
    pattern = _name_pattern(name)
    for quote in quotes:
        for match in pattern.finditer(quote.text):
            if prefixes is None or not _written_platform_before(quote.text[:match.start()], prefixes):
                return True
    return False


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


_WORD = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]+(?![A-Za-z0-9])")


_PARALLEL_GROUP = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]+(?:\s*(?:/|&|、|,|，|\+|和|及|与|and)\s*[A-Za-z]+)+(?![A-Za-z0-9])", re.IGNORECASE)


def platforms_mentioned(text: str, known: set[str]) -> set[str]:
    """原文中写出的平台前缀。known 为销售品表平台字段的全表取值；作为独立词出现即算
    （「XA_Gold」里的 XA 也算），与已知前缀并列写出的词（如 XA/XB 里表外的 XA）也算。"""
    found = {word.casefold() for word in _WORD.findall(text) if word.casefold() in known}
    for match in _PARALLEL_GROUP.finditer(text):
        tokens = {token.casefold() for token in re.split(r"\s*(?:/|&|、|,|，|\+|和|及|与|\band\b)\s*",
                                                          match.group(0), flags=re.IGNORECASE) if token}
        if tokens & known:
            found |= tokens
    return found


def tier_wording(name: str | None) -> bool:
    key = normalize_package_name(name or "")
    return any(word in key for word in TIER_WORDS)


def company_prefixes(rows: tuple[Offer, ...]) -> set[str]:
    """本公司销售品名首段（下划线前）即平台前缀，不用全局平台表。"""
    return {row.name.split("_", 1)[0].casefold() for row in rows if "_" in row.name}


_CONNECTORS = {"and", "or", "to", "from", "the", "upgrade", "plus"}


def words_before_own_tails(text: str, rows: tuple[Offer, ...]) -> set[str]:
    """本公司包名去掉首段后的名称（如 XB_Gold 的 Gold）前紧挨着的词，视为原文写出的平台
    （如「XA Gold」里的 XA），表外平台由此也能识别（第七轮）。连接词不算。"""
    found: set[str] = set()
    for tail in {row.name.split("_", 1)[1] for row in rows if "_" in row.name and row.kind == "基本"}:
        body = _name_pattern(tail).pattern.removeprefix("(?<![A-Za-z0-9])")
        for match in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z]+)[\s_\-－—–]+" + body, text, re.IGNORECASE):
            word = match.group(1).casefold()
            if word not in _CONNECTORS:
                found.add(word)
    return found


def platform_values(rows: tuple[Offer, ...]) -> set[str]:
    """销售品表「平台」字段的取值（小写，去空）。"""
    return {row.platform.strip().casefold() for row in rows if row.platform and row.platform.strip()}


def platform_of(offer: Offer) -> str | None:
    return offer.name.split("_", 1)[0].casefold() if "_" in offer.name else None


def expand_platforms(name: str | None, rows: tuple[Offer, ...]) -> dict[str, str] | None:
    """「DTT/DTH 某包」类并列平台写法按平台展开（#225 规则 5）：平台（小写）-> 该平台的名字。
    不是并列写法时返回 None。"""
    match = _PARALLEL.match(name or "")
    if match is None:
        return None
    prefixes = company_prefixes(rows)
    platforms = [token for token in _PLATFORM_SPLIT.split(match.group(1)) if token]
    if len(platforms) < 2 or any(token.casefold() not in prefixes for token in platforms):
        return None
    if len({token.casefold() for token in platforms}) != len(platforms):
        return None
    return {token.casefold(): f"{token} {match.group(2).strip()}" for token in platforms}


ALIAS_HINT = "简称 {raw} 按别名表取 {name}"
NORMALIZED_HINT = "包名 {raw} 按销售品表归一取 {name}"


def resolve_offer(rows: tuple[Offer, ...], name: str, kind: str, day: date, *,
                  aliases: PackageAliases | None = None, number: str | None = None) -> tuple[Offer | None, str]:
    """返回 (销售品, 方式)，方式为 exact / normalized / stripped / alias / ambiguous / none。

    在同公司在售同类包的全集上数命中（同平台多条同名记录也算歧义）：先按归一后的完整名；
    完整名无命中时，只剥掉一段本公司平台前缀后比对（更深的简称只走别名表）。
    当前已有多个候选时一律待核，别名不能消除歧义；别名只在归一无命中时使用。
    """
    key = normalize_package_name(name)
    if not key:
        return None, "none"
    active = [row for row in rows if row.active(day) and row.kind == kind]
    alias_name = aliases.lookup(number, name) if aliases is not None else None
    alias = [row for row in active if normalize_package_name(row.name) == normalize_package_name(alias_name)] \
        if alias_name else []
    full = [row for row in active if normalize_package_name(row.name) == key]
    prefixes = company_prefixes(rows)
    stripped = [row for row in active if "_" in row.name and row.name.split("_", 1)[0].casefold() in prefixes
                and normalize_package_name(row.name.split("_", 1)[1]) == key]
    hits, how = (full, "exact" if len(full) == 1 and full[0].name == name else "normalized") if full \
        else (stripped, "stripped")
    if len(hits) > 1:
        return None, "ambiguous"
    if alias_name and len(alias) != 1:
        # 别名登记的目标不在售（或不唯一）：按与命中不一致处理，两边都不采用（收敛轮 3）。
        return None, "ambiguous"
    if hits:
        # 别名与唯一命中不一致时两边都不采用。
        return (hits[0], how) if not alias or alias == hits else (None, "ambiguous")
    return (alias[0], "alias") if alias else (None, "none")


def resolve_packages(results: dict[str, FieldResult], *, levels_snapshot: Callable[[], PackageLevels],
                     rules: CompanyRules, today: date | None, aliases: PackageAliases | None = None,
                     hints: list[str] | None = None, policy_text: str = "") -> tuple[str, ...]:
    """policy_text：本条主段加续段的全文。出现两个及以上本公司平台时整项待核（并列平台展开按收敛线关闭）。"""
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
    base_platforms = {(row.platform or "").strip().casefold() for row in rows if row.active(day) and row.kind == "基本"}
    if "" in base_platforms or len(base_platforms) > 1:
        # 收敛线关闭（第二次，第七轮）：同公司在售基本包平台字段有两种以上取值或有空值
        # （无法证明单一平台）时一律待核。只有单一平台的公司才继续查表。
        return pending("package_company_multi_platform", unlooked_up=True)
    prefixes = company_prefixes(rows)
    text = "\n".join([policy_text, *(quote.text for quote in result.evidence)])
    # 平台集合只取私有销售品表「平台」字段（offer_level_type）的全表取值，不用名称首段：
    # 很多包名首段是普通词，按首段统计会把它们当成平台（第六轮）。
    known = platform_values(levels_snapshot().offers)
    own = platform_values(rows) | prefixes
    mentioned = platforms_mentioned(text, known) | words_before_own_tails(text, rows)
    if len(mentioned) >= 2 or mentioned - own:
        # 收敛线（#221 S-1-6 第四至六轮）：出现两个及以上平台，或写出的平台不在本公司销售品表里，
        # 整项待核，申请所列行保留供人工查看。
        return pending("package_multi_platform", unlooked_up=True)
    for row in result.value:
        if not _quoted_name(row.current_package, result.evidence, prefixes):
            return pending("package_name_missing_evidence", unlooked_up=True)
        if (benefit.value in ("升级权益", "特价优惠") and row.gift_package is not None
                and not _quoted_name(row.gift_package, result.evidence, prefixes)):
            return pending("package_name_missing_evidence", unlooked_up=True)
    selected = []
    seen = set()
    adjusted: list[str] = []

    def lookup(raw: str, *, current: bool) -> tuple[Offer | None, str]:
        # 别名只说明简称指哪个包，不说明它在申请里的位置：只在「当前节目包」位置按别名表取包（#225）。
        offer, how = resolve_offer(rows, raw, "基本", day, aliases=aliases if current else None, number=number)
        if offer is not None and how not in ("exact", "ambiguous", "none"):
            adjusted.append((ALIAS_HINT if how == "alias" else NORMALIZED_HINT).format(raw=raw, name=offer.name))
        return offer, how

    def expanded(row: RequestedPackage) -> list[tuple[str, str | None, bool]] | None:
        """按平台名配对（不按下标）。第三项为是否来自并列写法。"""
        currents = expand_platforms(row.current_package, rows)
        gifts = expand_platforms(row.gift_package, rows)
        if currents is None:
            # 受赠包是并列写法而当前包不是：配对不清，待核。
            return None if gifts is not None else [(row.current_package, row.gift_package, False)]
        if row.gift_package is None:
            return [(name, None, True) for name in currents.values()]
        if gifts is None or gifts.keys() != currents.keys():
            return None
        return [(currents[platform], gifts[platform], True) for platform in currents]

    for row in result.value:
        pairs = expanded(row)
        if pairs is None:
            return pending("package_lookup_pending")
        resolved = []
        for current_name, gift_name, parallel in pairs:
            current, _ = lookup(current_name, current=True)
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
                    if lookup(gift_name, current=False)[0] is not base:
                        return pending("gift_package_conflict")
            else:
                if gift_name is None:
                    return pending("gift_package_required")
                base, how = lookup(gift_name, current=False)
                # 受赠包一律须与当前包同平台，申请明写了其他平台前缀也待核（6.2，收敛轮 1）。
                if base is not None and platform_of(base) != platform_of(current):
                    return pending("gift_platform_mismatch")
            gift = copy_for(rows, base, day) if base else None
            if gift is None:
                return pending("package_copy_pending")
            selected.append(PackageRow(current_package=current.name, gift_package=gift.name))
        if len(pairs) > 1:
            adjusted.append(EXPANDED_HINT.format(raw=row.current_package, names="、".join(resolved)))
    results["packages"] = accept(result, selected, ValueSource.LOOKUP, rule="6.2.R6",
                                 inputs=("benefit_type", "company", "start_date", "packages"))
    if tiers is not None and not can_use_absence(tiers):
        # 本条有任何档位声明（不论状态）：整项待核，已查实的行保留供人工查看（收敛轮 4）。
        results["packages"] = issue(results["packages"], "package_tiers_unresolved")
    if adjusted and hints is not None:
        # 不自动补行：按申请所列行建单，提醒提交前核对。
        hints.extend([ROWS_HINT.format(count=len(selected)), *dict.fromkeys(adjusted)])
    return candidates
