"""RRULE tasks run in priority order and retain recurrence after completion."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_due_work_uses_heap_and_rrule_survives_completion(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    low = i.add(s, "Low", priority="C")
    high = i.add(s, "High", priority="A", scheduled="2026-12-17", repeat="FREQ=DAILY")
    r = i.run([s], today="2026-12-18")
    assert [c["id"] for c in r["calls"]] == [high, low]
    assert all(t["outcome"] == "review" for t in r["run"]["tasks"]), r
    completed = i.ledger(s, "set", high, "state=DONE", check=False)
    assert completed.returncode == 0, (
        "runner/ledger completion cannot advance approved RRULE: " + completed.stderr
    )
    state = i.state(s)[0]
    repeats = [t for t in state.values() if t.get("previous") == high]
    assert len(repeats) == 1 and repeats[0]["scheduled"] == "2026-12-18"
    assert repeats[0]["assignee"] == "miles"
    assert ["algos/scheduler.py", "pop"] in r["trace"], (
        "runner bypasses the scheduler heap"
    )
