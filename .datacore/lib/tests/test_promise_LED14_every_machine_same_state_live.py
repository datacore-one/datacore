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
    (b / "ledger").mkdir()
    paths = sorted((a / "ledger").glob("*.jsonl"))
    assert len(paths) >= 2
    for path in reversed(paths):
        shutil.copyfile(path, b / "ledger" / path.name)
    shutil.copytree(a / "log", b / "log")
    assert i.state(a) == i.state(b)
    assert sorted(i.records(a), key=lambda e: e["id"]) == sorted(
        i.records(b), key=lambda e: e["id"]
    )
    assert i.ledger(a, "print").stdout == i.ledger(b, "print").stdout


def test_concurrent_equal_clock_updates_converge_through_actual_sync(tmp_path):
    import json
    from _promise_sync import pair, sync

    i, a, b = pair(tmp_path)
    tid = i.add(a)
    sync(i, a)
    sync(i, b)
    i.ledger(a, "set", tid, "title=Alpha", writer="alpha@fixture")
    i.ledger(b, "set", tid, "title=Beta", writer="beta@fixture")
    alpha = json.loads((a / "ledger/alpha@fixture.jsonl").read_text().splitlines()[-1])
    beta = json.loads((b / "ledger/beta@fixture.jsonl").read_text().splitlines()[-1])
    assert alpha["lc"] == beta["lc"], "fixture did not create concurrent logical clocks"
    sync(i, a)
    sync(i, b)
    sync(i, a)
    assert i.state(a) == i.state(b)
    assert i.state(a)[0][tid]["title"] == "Beta"
    assert i.ledger(a, "print").stdout == i.ledger(b, "print").stdout
