"""从 BOSS 销售品级别导出生成 benefit-catalog.json 的受信目标包表。脚本不含任何私有数据。

用法：
    uv run python scripts/gen_benefit_catalog.py --source <boss_dvb_offer_level_YYYYMMDD.csv 或其所在目录> --out <输出目录>

package_names 取全部公司「在售」的「基本包」名称，去重后按字典序排列。本来源没有资费版本：输出文件已存在时原样保留其
tariffs，不存在时 tariffs 留空；已有文件不是有效 JSON 或 tariffs 不是列表时报错退出，不覆盖。
先写同目录临时文件、用解析器回读核对（包名数与资费数都须一致）后再改名替换，核对失败不动原文件。
同名包在多家公司出现时只记一次，到期目标包按名称唯一核实（与解析器 catalog_package 同口径）。
输出文件权限 0600。标准输出只含来源文件名、行数与 sha256。

回读核对（输出另含 pin_check：按私有配置 PACKAGE_PINS_FILE 或 --pins 指定的登记文件给出「一致／不符／未登记／登记文件缺失」）：
    1. sha256sum <输出目录>/benefit-catalog.json，与 output_sha256 一致；
    2. uv run python scripts/gen_benefit_catalog.py --verify <输出目录>/benefit-catalog.json
       用解析器同一读取函数加载，打印 package_names 条数，须与 package_names 一致且大于 0
       （格式不符时解析器会回退为空表，条数为 0）。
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
from qianshu.parse.benefits import load_benefit_catalog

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


def pin_check(path: Path, pins: Path | None) -> str:
    """钉定校验结果（G625）：一致 / 不符 / 未登记 / 登记文件缺失，供部署就绪自检引用。"""
    return pin_status(path, read_pins(pins or pins_file_from_config()))


def write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def existing_tariffs(path: Path) -> list:
    """已有受信表的 tariffs 原样保留；文件不存在时为空。"""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    try:
        tariffs = json.loads(raw.decode("utf-8-sig")).get("tariffs")
    except (UnicodeError, ValueError, AttributeError):
        sys.exit("已有 benefit-catalog.json 不是有效 JSON，未覆盖，请人工核对")
    if not isinstance(tariffs, list):
        sys.exit("已有 benefit-catalog.json 的 tariffs 不是列表，未覆盖，请人工核对")
    return tariffs


def verify(path: Path, pins: Path | None) -> int:
    names = len(load_benefit_catalog(path).package_names)
    print(json.dumps({"file": path.name, "pin_check": pin_check(path, pins), "sha256": sha256(path.read_bytes()), "package_names_loaded": names}, ensure_ascii=False))
    return 0 if names else 1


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
    total = 0
    names = set()
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True):
        total += 1
        if row["record_type"] == "OFFER" and row["offer_type"] == "基本" and row["status"] == "在售" \
                and row["offer_name"].strip() == row["offer_name"] and row["offer_name"]:
            names.add(row["offer_name"])
    target = args.out / "benefit-catalog.json"
    tariffs = existing_tariffs(target)
    data = (json.dumps({"tariffs": tariffs, "package_names": sorted(names)}, ensure_ascii=False, indent=1)
            + "\n").encode()
    temporary = target.with_name(target.name + ".tmp")
    write_private(temporary, data)
    catalog = load_benefit_catalog(temporary)
    if len(catalog.package_names) != len(names) or len(catalog.tariffs) != len(tariffs):
        temporary.unlink()
        sys.exit(f"生成结果回读不一致：写出 {len(names)} 个包名、{len(tariffs)} 条资费，"
                 f"解析器读到 {len(catalog.package_names)} 个、{len(catalog.tariffs)} 条；未替换原文件")
    os.replace(temporary, target)
    print(json.dumps({
        "source_file": source.name, "source_rows": total, "source_sha256": sha256(raw),
        "output_file": target.name, "package_names": len(names), "tariffs_kept": len(tariffs), "output_sha256": sha256(data),
        "pin_check": pin_check(target, args.pins),
        "readback": "解析器 load_benefit_catalog 读到的 package_names 条数 = package_names",
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
