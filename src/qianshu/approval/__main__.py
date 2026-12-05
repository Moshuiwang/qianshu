"""守望者用的台账命令（只动本地台账，不连邮箱、明道云或飞书）。

    python -m qianshu.approval status        --state PATH
    python -m qianshu.approval clear-stop    --state PATH --note 说明
    python -m qianshu.approval reset-test    --state PATH --note 说明
    python -m qianshu.approval reset-replay  --state PATH --note 说明

080 一次性只读演练（会连邮箱只读、明道云只读与模型，不发群、不写存档、不建单；参数见 drill_once.py）：

    python -m qianshu.approval drill-once --approval 演练档位文件 --env-file 业务私有配置 --mingdao-config 明道云私有配置 \
        --state 台账副本 --out 输出目录 --until 水位 --samples 样本上限 --budget-usd 费用上限 [--first N]
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from .ledger import Ledger, LedgerVersionError


def main(argv: list[str] | None = None) -> int:
    args_list = sys.argv[1:] if argv is None else list(argv)
    if args_list[:1] == ["drill-once"]:
        from .drill_once import main as drill_once_main

        return drill_once_main(args_list[1:])
    parser = argparse.ArgumentParser(prog="python -m qianshu.approval")
    parser.add_argument("command", choices=("status", "clear-stop", "reset-test", "reset-replay"))
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--note", default="")
    args = parser.parse_args(argv)
    if args.command != "status" and not args.note.strip():
        parser.error("清除与重置须写 --note（依据与裁定号）。")
    if not args.state.exists():
        print("台账不存在。", file=sys.stderr)
        return 2
    try:
        ledger = Ledger(args.state)
    except LedgerVersionError as error:
        print(str(error), file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc)
    try:
        if args.command == "clear-stop":
            count = ledger.clear_stop(args.note.strip(), now)
            print(f"已清除停写位 {count} 条，时刻 {now.isoformat()}")
        elif args.command == "reset-test":
            ledger.reset_test_quota(args.note.strip(), now)
            print(f"已重置测试档额度，时刻 {now.isoformat()}")
        elif args.command == "reset-replay":
            ledger.reset_replay(args.note.strip(), now)
            print(f"已重开演练回放，时刻 {now.isoformat()}")
        else:
            active = ledger.stop_active()
            print(f"停写位：{'生效（' + active['set_at'] + '）' if active else '无'}")
            print(f"测试档本轮已建：{ledger.test_sends_since_reset()}")
            print(f"建单记录：{len(ledger.sends())} 条；回放已解析：{ledger.replay_parsed()} 封")
            for row in ledger.sends():
                if row["status"] == "pending_guardian":
                    print(f"待守望者核对：测试单 {row['name']}，记录 {row['record_id']}，不一致字段 {row['detail']}")
                elif row["status"] == "manual_delete":
                    print(f"待人工删除：测试单 {row['name']}，记录 {row['record_id']}")
    finally:
        ledger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
