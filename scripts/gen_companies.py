"""从明道云公司表的本地只读导出生成解析用的 companies.tsv 与 company-ids.tsv。脚本不含任何私有数据。

用法：
    uv run python scripts/gen_companies.py --source <导出 JSON> --out <输出目录> \\
        --field-number <公司编号控件> --field-name <公司名称控件> --field-local <中文简称控件> \\
        --field-group <国家分组控件> --field-status <状态控件>

来源：导出 JSON 中 company.rows 的每一行是一家公司（rowid 为明道云公司 ID）。列映射：
    公司内部编号 <- --field-number（与 BOSS 销售品表 company_id 同值，解析查节目包时按它核对）
    公司显示名   <- --field-name（与 BOSS 销售品表 company_name 同值）
    国家         <- 同一 --field-group 分组内、--field-local 恰为 rules/countries.txt 国家名或中文别名的那家公司的国家
    关键词       <- 默认公司留空；同组其他公司取 --field-local 去掉国家名、分隔符和「公司」后的余下部分
    公司ID       <- rowid（只写进 company-ids.tsv，供节目包别名表按公司 ID 查）
--field-status 不为 1 的行、找不到所属国家的行跳过并计数。关键词为空或同国重复时报错退出，不写文件。
输出文件权限 0600。先写同目录临时文件，两份都用解析器同一读取函数回读核对后再改名替换；核对失败删掉临时文件、
不动原文件。标准输出只含来源文件名、行数、跳过数与 sha256。

回读核对（输出另含 pin_check：按私有配置 PACKAGE_PINS_FILE 或 --pins 指定的登记文件给出「一致／不符／未登记／登记文件缺失」）：
    1. sha256sum 两个输出文件，与 output_sha256 / ids_sha256 一致；
    2. uv run python scripts/gen_companies.py --verify <输出目录>/companies.tsv
       用解析器同一读取函数加载，打印公司数，须与 output_rows 一致（表无效时解析器返回 0）。
"""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from qianshu.parse.package_aliases import decode_company_ids, pin_status, pins_file_from_config, read_pins
from qianshu.parse.companies import load_company_rules

RULES = Path(__file__).resolve().parent.parent / "rules"
HEADER = "国家\t关键词\t公司内部编号\t公司显示名\n"
IDS_HEADER = "公司内部编号\t公司ID\n"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def countries() -> dict[str, str]:
    """中文写法 -> countries.txt 规范国家名。"""
    names = {}
    for line in (RULES / "countries.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        canonical, *aliases = (cell.strip() for cell in line.split("\t"))
        for term in (canonical, *aliases):
            if re.search(r"[一-鿿]", term):
                names[term] = canonical
    return names


def keyword(local: str, terms: list[str]) -> str:
    rest = local
    for term in sorted(terms, key=len, reverse=True):
        if rest.startswith(term):
            rest = rest[len(term):]
            break
    rest = re.sub(r"公司$", "", rest.strip(" -_－—"))
    return rest.strip(" -_－—")


def pin_check(path: Path, pins: Path | None) -> str:
    """钉定校验结果（G625）：一致 / 不符 / 未登记 / 登记文件缺失，供部署就绪自检引用。"""
    return pin_status(path, read_pins(pins or pins_file_from_config()))


def write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def loaded_count(path: Path) -> int:
    rules = load_company_rules(RULES, path)
    return sum(len(rows) for rows in (rules.table or {}).values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--pins", type=Path, help="钉定登记文件（sha256sum 格式），默认取私有配置 PACKAGE_PINS_FILE")
    for name in ("number", "name", "local", "group", "status"):
        parser.add_argument(f"--field-{name}")
    args = parser.parse_args()
    if args.verify:
        count = loaded_count(args.verify)
        print(json.dumps({"file": args.verify.name, "pin_check": pin_check(args.verify, args.pins), "sha256": sha256(args.verify.read_bytes()),
                          "companies_loaded": count}, ensure_ascii=False))
        return 0 if count else 1
    fields = [args.field_number, args.field_name, args.field_local, args.field_group, args.field_status]
    if not args.source or not args.out or not all(fields):
        parser.error("需要 --source、--out 与全部 --field-* 参数，或单独使用 --verify")
    raw = args.source.read_bytes()
    rows = json.loads(raw)["company"]["rows"]
    names = countries()
    by_group: dict[str, str] = {}
    for row in rows:
        local = (row.get(args.field_local) or "").strip()
        if str(row.get(args.field_status)) == "1" and local in names:
            group = str(row.get(args.field_group))
            if by_group.setdefault(group, names[local]) != names[local]:
                sys.exit("同一国家分组对应多个国家，请人工核对")
    lines, ids, skipped = [], [], 0
    seen: dict[tuple[str, str], str] = {}
    for row in rows:
        number = str(row.get(args.field_number) or "").strip()
        display = (row.get(args.field_name) or "").strip()
        local = (row.get(args.field_local) or "").strip()
        country = by_group.get(str(row.get(args.field_group)))
        if str(row.get(args.field_status)) != "1" or not country or not number or not display:
            skipped += 1
            continue
        terms = [term for term, canonical in names.items() if canonical == country]
        word = "" if local in names else keyword(local, terms)
        if local not in names and not word:
            sys.exit("非默认公司缺少可用关键词，请人工核对")
        if (country, word.casefold()) in seen:
            sys.exit("同一国家关键词重复，请人工核对")
        seen[country, word.casefold()] = display
        lines.append(f"{country}\t{word}\t{number}\t{display}\n")
        ids.append(f"{number}\t{row['rowid']}\n")
    data = (HEADER + "".join(lines)).encode("utf-8")
    id_data = (IDS_HEADER + "".join(ids)).encode("utf-8")
    target, id_target = args.out / "companies.tsv", args.out / "company-ids.tsv"
    temporary, id_temporary = (path.with_name(path.name + ".tmp") for path in (target, id_target))
    write_private(temporary, data)
    write_private(id_temporary, id_data)
    count = loaded_count(temporary)
    id_count = len(decode_company_ids(id_temporary.read_bytes()))
    if count != len(lines) or id_count != len(ids):
        temporary.unlink()
        id_temporary.unlink()
        sys.exit(f"生成结果回读不一致：写出 {len(lines)} 家、{len(ids)} 条编号，"
                 f"解析器读到 {count} 家、{id_count} 条；未替换原文件")
    os.replace(temporary, target)
    os.replace(id_temporary, id_target)
    print(json.dumps({
        "source_file": args.source.name, "source_rows": len(rows), "source_sha256": sha256(raw),
        "skipped_rows": skipped, "output_file": target.name, "output_rows": len(lines),
        "output_sha256": sha256(data), "ids_file": id_target.name, "ids_rows": len(ids),
        "ids_sha256": sha256(id_data),
        "pin_check": {target.name: pin_check(target, args.pins), id_target.name: pin_check(id_target, args.pins)},
        "readback": "解析器 load_company_rules 读到的公司数 = output_rows",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
