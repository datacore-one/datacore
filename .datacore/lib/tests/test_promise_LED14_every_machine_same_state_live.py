"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shutil
from _promise_live import Install


def test_same_history_replays_identically_across_processes_and_file_order(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("2-two")
    tid = i.add(a)
    i.ledger(a, "set", tid, "title=Changed", "priority=A", writer="other@fixture")
    i.run([a])
    shutil.copytree(a / "ledger", b / "ledger")
    shutil.copytree(a / "log", b / "log")
    assert i.state(a) == i.state(b)
    assert sorted(i.records(a), key=lambda e: e["id"]) == sorted(
        i.records(b), key=lambda e: e["id"]
    )
    assert i.ledger(a, "print").stdout == i.ledger(b, "print").stdout
