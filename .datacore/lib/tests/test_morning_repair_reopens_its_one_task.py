"""One repair task per fault, reopened when the fault comes back (memory note
ENG-2026-12-06-053; seen 13 December 2026).

2-datacore holds three repair tasks in REVIEW for one red check, "cadence plur
bizdev pipeline-review": `repair-…-review`, `…-20261127` and `…-20261128`. The old
ledger's sweep filed a new dated task each night while the first sat in review, and
the migration kept them without the `repair:<fault>` key. Today's sweep looks only at
keyed tasks, so it cannot see them: the next red night would file a fourth. And when
the keyed task is DONE and the fault returns, `ensure` adds a new task instead of
reopening the one there is.

Done when: a migrated repair task (no key, its `fault` recorded) counts as the
fault's task; a fault whose only task is DONE gets that task reopened, not a new
one; a cancelled one is still not refiled.
"""
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import morning_repair as M  # noqa: E402
import taskledger  # noqa: E402
from tests.test_morning_repair_one_open_item import run_sweep  # noqa: E402

FAULT = "cadence-plur-bizdev-pipeline-review"
FINDING = {"id": FAULT, "kind": "cadence", "title": "cadence plur bizdev pipeline-review is red", "evidence": "2 day(s) late"}


def _tasks(space):
    return [t for t in taskledger.state_of(space)[0].values() if t.get("fault") == FAULT]


def test_a_migrated_repair_task_without_a_key_is_the_faults_task(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    led = taskledger.Ledger(space, "migration@mac")
    # The migration kept the old id: its create event names the task.
    tid = led.append("create", f"repair-{FAULT}", {"title": f"Repair: {FINDING['title']}", "state": "TODO",
                                                    "fault": FAULT, "assignee": "tris"})["task"]
    assert tid == f"repair-{FAULT}"
    led.set(tid, state="REVIEW")
    M.sweep()
    assert [t["id"] for t in _tasks(space)] == [tid], "no second task beside the migrated one"


def test_a_done_repair_task_is_reopened_when_the_fault_comes_back(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    led = taskledger.Ledger(space, "winston@box")
    tid = led.add("Repair: old", key=f"repair:{FAULT}", fault=FAULT, assignee="miles")
    led.set(tid, state="DONE")
    M.sweep()
    tasks = _tasks(space)
    assert [t["id"] for t in tasks] == [tid], tasks
    assert tasks[0]["state"] == "TODO"


def test_a_cancelled_repair_task_is_still_not_refiled(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    led = taskledger.Ledger(space, "winston@box")
    tid = led.add("Repair: declined", key=f"repair:{FAULT}", fault=FAULT, assignee="miles")
    led.set(tid, state="CANCELLED")
    M.sweep()
    tasks = _tasks(space)
    assert [t["id"] for t in tasks] == [tid] and tasks[0]["state"] == "CANCELLED"
