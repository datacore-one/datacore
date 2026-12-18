"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def test_missing_writer_history_is_recovered_from_other_checkout(tmp_path):
    from _promise_sync import pair, sync

    i, a, b = pair(tmp_path)
    tid = i.add(a)
    sync(i, a)
    sync(i, b)
    path = next((b / "ledger").glob("*.jsonl"))
    original = path.read_bytes()
    path.unlink()
    sync(i, b)
    assert path.exists() and path.read_bytes() == original, (
        "sync did not restore missing history"
    )
    assert tid in i.state(b)[0]
