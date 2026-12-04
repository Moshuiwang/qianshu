"""0.6.4.3（G696）守望者一次性命令 delete-test：只补删删除前置失败、删除请求从未发出的【测试】单。"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from qianshu.approval import service as S
from qianshu.approval.ledger import Ledger
from qianshu.approval.ports import Deleted, Failed

RECORD = "22222222-2222-4222-8222-222222222222"
NOW = datetime(2026, 12, 4, 14, 0, tzinfo=UTC)


class FakeMingdao:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or Deleted()

    def delete_test(self, record_id, ledger_name):
        self.calls.append((record_id, ledger_name))
        return self.result


@pytest.fixture
def ledger(tmp_path):
    led = Ledger(tmp_path / "approval.sqlite3")
    yield led
    led.close()


def add_row(ledger, *, status="delete_failed", detail="状态历史无法证明未提交", test=True, name="【测试】合成政策"):
    send_id = ledger.register_send("test", "app-1", "k1", name, test, NOW)
    ledger.update_send(send_id, status, NOW, record_id=RECORD, detail=detail)
    return send_id


def status_of(ledger, send_id):
    return next(row for row in ledger.sends() if row["id"] == send_id)["status"]


def test_precheck_failed_row_deleted_once(ledger):
    send_id = add_row(ledger)
    mingdao = FakeMingdao()
    code, line = S.delete_test_once(ledger, mingdao, lambda: NOW)
    assert code == 0 and mingdao.calls == [(RECORD, "【测试】合成政策")]
    assert status_of(ledger, send_id) == "delete_deleted"
    assert f"send {send_id}：deleted" in line and RECORD not in line and RECORD[:8] in line
    # 已删成功的行再跑一次：不再处理、不再发
    code, _ = S.delete_test_once(ledger, mingdao, lambda: NOW, send_id=send_id)
    assert code == 2 and len(mingdao.calls) == 1


def test_failed_result_recorded(ledger):
    send_id = add_row(ledger)
    code, line = S.delete_test_once(ledger, FakeMingdao(Failed("状态历史显示进过其他状态")), lambda: NOW)
    assert code == 1 and status_of(ledger, send_id) == "delete_failed" and "进过其他状态" in line


@pytest.mark.parametrize(("status", "detail"), [
    ("delete_failed", "官方删除被拒（如 50013 无权限），单据保留，不重试"),
    ("delete_failed", "删除请求未确认，回读仍见记录，单据保留，不重试"),
    ("deleting", None),
    ("delete_unknown", "删除后回读未确认"),
])
def test_rows_with_request_sent_refused(ledger, status, detail):
    send_id = add_row(ledger, status=status, detail=detail)
    mingdao = FakeMingdao()
    code, line = S.delete_test_once(ledger, mingdao, lambda: NOW, send_id=send_id)
    assert code == 2 and "拒绝" in line and mingdao.calls == []
    assert status_of(ledger, send_id) == status
    code, _ = S.delete_test_once(ledger, mingdao, lambda: NOW)
    assert code == 2 and mingdao.calls == []


@pytest.mark.parametrize("case", ["not_test", "no_prefix"])
def test_non_test_rows_refused(ledger, case):
    send_id = add_row(ledger, test=case != "not_test", name="合成政策" if case == "no_prefix" else "【测试】合成政策")
    mingdao = FakeMingdao()
    code, _ = S.delete_test_once(ledger, mingdao, lambda: NOW, send_id=send_id)
    assert code == 2 and mingdao.calls == []


def test_only_one_row_per_run(ledger):
    first, second = add_row(ledger), add_row(ledger)
    mingdao = FakeMingdao()
    S.delete_test_once(ledger, mingdao, lambda: NOW)
    assert len(mingdao.calls) == 1
    assert status_of(ledger, first) == "delete_deleted" and status_of(ledger, second) == "delete_failed"


def test_refused_while_main_process_running(tmp_path, ledger):
    """常驻主路进程组存活：拒绝，台账不动，不装配明道云。"""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        (tmp_path / "approval-060.pgid").write_text(str(os.getpgid(child.pid)))
        assert S.main_running(tmp_path)
        args = SimpleNamespace(approval=None, trial_switches=None, env_file=None, mingdao_config=None, id=None)
        assert S.delete_test_main(args, run_dir=tmp_path) == 2
    finally:
        child.kill()
        child.wait()
    # 进程已退：残留登记文件不算在跑
    assert not S.main_running(tmp_path)


def test_cli_parses_delete_test(monkeypatch):
    from qianshu import __main__ as M

    seen = {}
    monkeypatch.setattr(S, "delete_test_main", lambda args: seen.update(id=args.id) or 0)
    assert M.main(["--approval", "a.env", "--env-file", "b.env", "--mingdao-config", "m.json",
                   "delete-test", "--id", "7"]) == 0
    assert seen == {"id": 7}
    with pytest.raises(SystemExit):
        M.main(["delete-test"])
