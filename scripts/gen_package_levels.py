"""从 BOSS 销售品级别导出生成解析用的 package-levels.csv。脚本不含任何私有数据。

用法：
    uv run python scripts/gen_package_levels.py --source <boss_dvb_offer_level_YYYYMMDD.csv 或其所在目录> --out <输出目录>

--source 为目录时取其中文件名排序最后的 boss_dvb_offer_level_*.csv。
只保留 OFFER 行与解析所需的 13 列；汇总行（COMPANY_SUMMARY 等）解析时本就跳过。
输出文件权限 0600。标准输出只含来源文件名、行数与 sha256，不含业务数据。

回读核对（输出另含 pin_check：按私有配置 PACKAGE_PINS_FILE 或 --pins 指定的登记文件给出「一致／不符／未登记／登记文件缺失」）：
    1. sha256sum <输出目录>/package-levels.csv，与本脚本打印的 output_sha256 一致；
    2. uv run python scripts/gen_package_levels.py --verify <输出目录>/package-levels.csv
       用解析器同一读取函数重新加载，打印销售品行数，须与 output_rows 一致且大于 0。
"""

import argparse
import csv
import hashlib
import io
import json
import os
import sys
from pathlib import Path

from qianshu.parse.package_aliases import pin_status, pins_file_from_config, read_pins
from qianshu.parse.package_levels import decode_package_levels

COLUMNS = ("record_type company_id company_name offer_id offer_name offer_type is_synchronized "
           "parent_offer_id offer_level_type offer_level status sale_start_date sale_end_date").split()
PATTERN = "boss_dvb_offer_level_*.csv"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pick_source(path: Path) -> Path:
    if path.is_dir():
        found = sorted(path.glob(PATTERN))
        if not found:
            sys.exit(f"目录中没有 {PATTERN}")
        return found[-1]
    return path


def build(source: bytes) -> tuple[bytes, int, int]:
    reader = csv.DictReader(io.StringIO(source.decode("utf-8-sig"), newline=""), strict=True)
    missing = set(COLUMNS) - set(reader.fieldnames or ())
    if missing:
        sys.exit(f"来源缺少列：{sorted(missing)}")
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out, fieldnames=COLUMNS, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    total = kept = 0
    for row in reader:
        total += 1
        if row["record_type"] == "OFFER":
            writer.writerow(row)
            kept += 1
    return out.getvalue().encode("utf-8"), total, kept


def pin_check(path: Path, pins: Path | None) -> str:
    """钉定校验结果（G625）：一致 / 不符 / 未登记 / 登记文件缺失，供部署就绪自检引用。"""
    return pin_status(path, read_pins(pins or pins_file_from_config()))


def write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def verify(path: Path, pins: Path | None) -> int:
    offers = len(decode_package_levels(path.read_bytes()).offers)
    print(json.dumps({"file": path.name, "pin_check": pin_check(path, pins), "sha256": sha256(path.read_bytes()), "offers_loaded": offers}, ensure_ascii=False))
    return 0 if offers else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--pins", type=Path, help="钉定登记文件（sha256sum 格式），默认取私有配置 PACKAGE_PINS_FILE")
    args = parser.parse_args()
    if args.verify:
        return verify(args.verify, args.pins)
    if not args.source or not args.out:
        parser.error("需要 --source 与 --out，或单独使用 --verify")
    source = pick_source(args.source)
    raw = source.read_bytes()
    data, total, kept = build(raw)
    loaded = len(decode_package_levels(data).offers)
    if loaded != kept:
        sys.exit(f"生成结果回读不一致：写出 {kept} 行，解析器读到 {loaded} 行")
    target = args.out / "package-levels.csv"
    write_private(target, data)
    print(json.dumps({
        "source_file": source.name, "source_rows": total, "source_sha256": sha256(raw),
        "output_file": target.name, "output_rows": kept, "output_sha256": sha256(target.read_bytes()),
        "pin_check": pin_check(target, args.pins),
        "readback": "解析器 decode_package_levels 读到的销售品行数 = output_rows",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
