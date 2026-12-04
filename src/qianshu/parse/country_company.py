"""适用国家查表、公司线索及明示主体的 R10 核对。

F7（0.6.4，Trace #221）：
- 签名档里的公司名不当作明示主体或公司线索：引文全部落在正文签名档里时，按「原文未写」处理。
- 明示主体写的是私有对照表里登记的关键词（别名，如 G633 某国「自营 / 合资」）时，按该关键词对应的公司取值
  （规则 R10.alias），不再判与显示名冲突。
"""

import re
from collections.abc import Callable
from dataclasses import replace

from .companies import CompanyRules
from .evidence import accept, can_use_absence, issue, verified_value
from .protocol import Evidence, FieldResult, Finding, StatementStatus, ValueSource
from .scope import company_mentioned, country_matches


FIELDS = ("country", "company", "company_keyword")
# 签名档起点：单独成行的结束语或分隔线（之后的内容视为签名档）。
_CLOSING = re.compile(
    r"^[ \t]*(?:--|—{2,}|_{3,}|best regards|kind regards|warm regards|regards|best wishes|thanks(?: and regards)?|"
    r"thank you|cheers|br|此致|敬礼|顺祝商祺|祝好|谢谢|多谢)[ \t,，.。!！:：]*$",
    re.IGNORECASE | re.MULTILINE)


def signature_start(text: str) -> int | None:
    """正文里最后一处结束语行的起点；没有时返回 None。"""
    starts = [match.start() for match in _CLOSING.finditer(text)]
    return starts[-1] if starts else None


def signature_check(blocks) -> Callable[[Evidence], bool]:
    """blocks：来源块 id → 块文本。引文的 span 以块为基准。"""
    cut = {key: signature_start(text) for key, text in blocks.items()}

    def in_signature(quote: Evidence) -> bool:
        start = cut.get(quote.span.source_id)
        return start is not None and quote.span.start >= start

    return in_signature


def _unwritten(result: FieldResult) -> FieldResult:
    statement = Finding(status=StatementStatus.UNWRITTEN, reason_code="signature_only", value=None,
                        candidates=[], evidence=[])
    return replace(result, statement=statement, value=None, has_value=False, source=None, issues=(),
                   evidence=(), needs_confirmation=False)


def _from_signature(result: FieldResult, in_signature) -> bool:
    quotes = (*result.statement.evidence, *result.evidence)
    return bool(in_signature and verified_value(result) and quotes and all(in_signature(q) for q in quotes))


def _alias_row(rows, subject: FieldResult):
    """明示主体不是任何显示名、但提到恰好一家公司登记的关键词时，返回该公司行。"""
    if not (verified_value(subject) and isinstance(subject.value, str)):
        return None
    if subject.value.casefold() in {row.display_name.casefold() for row in rows.values()}:
        return None
    hits = [row for keyword, row in rows.items() if keyword and company_mentioned(keyword, [subject.value])]
    return hits[0] if hits and len({row.display_name for row in hits}) == 1 else None


def resolve_country_company(results: dict[str, FieldResult], rules: CompanyRules,
                            in_signature: Callable[[Evidence], bool] | None = None) -> None:
    for name in ("company", "company_keyword"):
        if _from_signature(results[name], in_signature):
            results[name] = _unwritten(results[name])
    country, subject, clues = (results[name] for name in FIELDS)
    if verified_value(country):
        matches = country_matches([country.value], rules.countries, exact=True)
        if len(matches) != 1:
            country = issue(country, "unknown_country")
        else:
            country = accept(country, next(iter(matches)), ValueSource.LOOKUP, rule="R10")
        results["country"] = country

    if not verified_value(country) or not (verified_value(clues) or can_use_absence(clues)):
        results["company"] = issue(subject, "company_inputs_pending")
        return
    rows = (rules.table or {}).get(country.value, {})
    keywords = clues.value if verified_value(clues) else ()
    matches = [row for keyword, row in rows.items()
               if keyword and company_mentioned(keyword, keywords)]
    alias = None if matches else _alias_row(rows, subject)
    if len(matches) == 1:
        row, rule = matches[0], "R10.keyword"
    elif alias is not None:
        row, rule = alias, "R10.alias"
    elif can_use_absence(clues) and not verified_value(subject):
        row, rule = rows.get(""), "R10.default_company"
    else:
        results["company"] = issue(subject, "company_lookup_unresolved")
        return
    if row is None:
        results["company"] = issue(subject, "company_lookup_unresolved")
    elif alias is None and verified_value(subject) and subject.value.casefold() != row.display_name.casefold():
        results["company"] = issue(subject, "company_subject_conflict")
    elif verified_value(subject) or can_use_absence(subject):
        subject_evidence = (*subject.evidence, *clues.evidence, *country.evidence)
        results["company"] = accept(subject, row.display_name, ValueSource.LOOKUP,
                                    rule=rule, inputs=FIELDS, evidence=subject_evidence)
