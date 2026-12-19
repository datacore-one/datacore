"""RRULE tasks run in priority order and retain recurrence after completion."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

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


@pytest.mark.parametrize("rule,days", [("FREQ=DAILY", 1), ("FREQ=WEEKLY", 7)])
def test_due_work_uses_heap_and_rrule_survives_completion(tmp_path, rule, days):
    i = Install(tmp_path)
    s = i.repo()
    today = datetime.now(timezone.utc).date()
    low = i.add(s, "Low", priority="C")
    high = i.add(s, "High", priority="A", scheduled=(today - timedelta(days=days)).isoformat(), repeat=rule)
    r = i.run([s], today=today.isoformat())
    assert [c["id"] for c in r["calls"]] == [high, low]
    assert all(t["outcome"] == "review" for t in r["run"]["tasks"]), r
    from _promise_arch import observe
    completed = observe(i, "import taskledger as L; result=L.main(['--space',sys.argv[1],"
                        "'--writer','owner@fixture','set',sys.argv[2],'state=DONE'])", s, high)
    assert completed['result'] == 0, completed
    state = i.state(s)[0]
    repeats = [t for t in state.values() if t.get("previous") == high]
    assert len(repeats) == 1 and repeats[0]["scheduled"] == today.isoformat()
    assert repeats[0]["assignee"] == "miles"
    assert ["algos/scheduler.py", "next_occurrence"] in r['trace'] + completed['calls'], (r, completed)
    assert ["algos/scheduler.py", "pop"] in r["trace"], (
        "runner bypasses the scheduler heap"
    )


def test_supported_org_repeater_keeps_an_exact_next_occurrence(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    today = datetime.now(timezone.utc).date()
    tid = i.add(s, scheduled=today.isoformat(), repeat='+1d')
    assert i.run([s])['calls']
    i.ledger(s, 'set', tid, 'state=DONE')
    children = [t for t in i.state(s)[0].values() if t.get('previous') == tid]
    assert len(children) == 1 and children[0]['scheduled'] == (today + timedelta(days=1)).isoformat()
    assert children[0]['assignee'] == 'miles' and children[0]['repeat'] == '+1d'
