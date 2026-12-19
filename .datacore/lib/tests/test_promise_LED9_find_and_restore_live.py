"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest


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


@pytest.mark.parametrize("location", ["origin-only", "parked-branch", "unreachable-commit"])
def test_recovery_finds_history_in_each_retained_location(tmp_path, location):
    from _promise_sync import pair, sync

    i, a, b = pair(tmp_path)
    if location != "origin-only":
        i.git(a, "checkout", "-qb", "saved-history")
    tid = i.add(a, "Preserve this historical task")
    i.git(a, "add", "ledger")
    i.git(a, "commit", "-qm", "historical record", "--", "ledger")
    recorded = {p.name: p.read_bytes() for p in (a / "ledger").glob("*.jsonl")}
    if location == "origin-only":
        i.git(a, "push")
        target = b
    else:
        i.git(a, "checkout", "main")
        if location == "unreachable-commit":
            # Only a synthetic fixture branch is removed; the commit remains in its reflog.
            i.git(a, "branch", "-D", "saved-history")
        target = a
    i.ledger(target, "cycle", check=False)
    recovered, problems = i.state(target)
    assert tid in recovered, f"recovery missed {location}: {problems}"
    assert {p.name: p.read_bytes() for p in (target / "ledger").glob("*.jsonl")} == recorded
