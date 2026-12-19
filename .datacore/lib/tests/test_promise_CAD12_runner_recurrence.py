"""RRULE tasks run in priority order and retain recurrence after completion."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def test_future_work_is_not_run_and_equal_priority_due_work_is_stable(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    future = i.add(s, "Future", priority="A", scheduled="2026-12-19")
    later = i.add(s, "Later due", priority="B", scheduled="2026-12-18")
    earlier = i.add(s, "Earlier due", priority="B", scheduled="2026-12-17")
    first_tie = i.add(s, "Tie first", priority="C", scheduled="2026-12-18")
    second_tie = i.add(s, "Tie second", priority="C", scheduled="2026-12-18")
    before = i.state(s)[0]
    tied = sorted(
        (first_tie, second_tie), key=lambda tid: (before[tid]["created"], tid)
    )
    result = i.run([s], today="2026-12-18")
    assert [c["id"] for c in result["calls"]] == [earlier, later, *tied], result
    assert i.state(s)[0][future]["state"] == "NEXT"


def test_due_work_uses_heap_and_rrule_survives_completion(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    today = datetime.now(timezone.utc).date()
    low = i.add(s, "Low", priority="C")
    high = i.add(s, "High", priority="A", scheduled=(today - timedelta(days=1)).isoformat(), repeat="FREQ=DAILY")
    r = i.run([s], today=today.isoformat())
    assert [c["id"] for c in r["calls"]] == [high, low]
    assert all(t["outcome"] == "review" for t in r["run"]["tasks"]), r
    completed = i.ledger(s, "set", high, "state=DONE", check=False)
    assert completed.returncode == 0, (
        "runner/ledger completion cannot advance approved RRULE: " + completed.stderr
    )
    state = i.state(s)[0]
    repeats = [t for t in state.values() if t.get("previous") == high]
    assert len(repeats) == 1 and repeats[0]["scheduled"] == today.isoformat()
    assert repeats[0]["assignee"] == "miles"
    assert ["algos/scheduler.py", "pop"] in r["trace"], (
        "runner bypasses the scheduler heap"
    )
