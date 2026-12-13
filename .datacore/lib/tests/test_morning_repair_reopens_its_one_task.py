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


# --- review of #488, round 2 (13 December 2026) ---------------------------------
# On 7 December the sweep refiled two faults whose only repair task was a migrated
# one the owner had cancelled; 14 faults were in that state on 13 December.

def _migrated(space, suffix, state, **extra):
    led = taskledger.Ledger(space, "migration@mac")
    tid = led.append("create", f"repair-{FAULT}{suffix}", {"title": "Repair: old", "state": "TODO",
                                                           "fault": FAULT, "assignee": "tris", **extra})["task"]
    if state != "TODO":
        led.set(tid, state=state)
    return tid


def test_a_cancelled_migrated_task_is_not_refiled(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    old = _migrated(space, "-20261125", "CANCELLED")
    M.sweep()
    assert [t["id"] for t in _tasks(space)] == [old]


def test_a_done_task_beside_a_cancelled_one_files_no_third(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    _migrated(space, "-20261125", "CANCELLED")
    led = taskledger.Ledger(space, "winston@box")
    keyed = led.add("Repair: x", key=f"repair:{FAULT}", fault=FAULT, assignee="tris")
    led.set(keyed, state="DONE")
    M.sweep()
    assert len(_tasks(space)) == 2


def test_the_latest_closed_task_is_reopened_not_the_last_id(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    old = _migrated(space, "", "DONE")
    led = taskledger.Ledger(space, "winston@box")
    keyed = led.add("Repair: x", key=f"repair:{FAULT}", fault=FAULT, assignee="tris")
    led.set(keyed, state="DONE")
    M.sweep()
    st = {t["id"]: t["state"] for t in _tasks(space)}
    assert st == {old: "DONE", keyed: "TODO"}, st


def test_a_reopened_task_starts_without_its_old_run(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    keyed = taskledger.Ledger(space, "winston@box").add("Repair: x", key=f"repair:{FAULT}", fault=FAULT,
                                                        assignee="tris")
    tris = taskledger.Ledger(space, "tris@hermes")
    tris.claim(keyed)
    tris.set(keyed, failures=2, plan="old plan", attempt="r1", waiting_for="x")
    tris.set(keyed, state="REVIEW")
    tris.release(keyed)
    # the sweep writes closed_reason, the job check writes resolution (review round 4)
    taskledger.Ledger(space, "gregor@mac").set(keyed, state="DONE", closed_reason="check passed", resolution="fixed")
    M.sweep()
    t = {x["id"]: x for x in _tasks(space)}[keyed]
    assert t["state"] == "TODO"
    assert not any(t.get(k) for k in ("failures", "plan", "attempt", "waiting_for", "closed_reason", "resolution")), t
    assert t.get("reopened"), "the task records that it was reopened"


# --- review of #488, round 3 (13 December 2026) ---------------------------------
# 227 of the 250 migrated repair tasks in 2-datacore carry no `fault`: their id
# (repair-<fault> or repair-<fault>-<YYYYMMDD>) is the only link to the fault.

def _migrated_bare(space, suffix, state):
    led = taskledger.Ledger(space, "migration@mac")
    tid = led.append("create", f"repair-{FAULT}{suffix}", {"title": "Repair: old", "state": "TODO",
                                                           "assignee": "tris"})["task"]
    if state != "TODO":
        led.set(tid, state=state)
    return tid


def _all_for_fault(space):
    return {t["id"]: t["state"] for t in taskledger.state_of(space)[0].values()
            if t.get("fault") == FAULT or str(t["id"]).startswith(f"repair-{FAULT}")}


def test_a_cancelled_migrated_task_without_its_fault_is_still_declined(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    old = _migrated_bare(space, "-20261125", "CANCELLED")
    M.sweep()
    assert _all_for_fault(space) == {old: "CANCELLED"}


def test_an_owners_deferral_is_never_overridden_by_an_older_done_task(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch, findings=[FINDING])
    later = _migrated(space, "-20261125", "TODO")       # created first ...
    led = taskledger.Ledger(space, "winston@box")
    keyed = led.add("Repair: x", key=f"repair:{FAULT}", fault=FAULT, assignee="tris")
    led.set(keyed, state="DONE")
    taskledger.Ledger(space, "gregor@mac").set(later, state="DEFERRED")   # ... deferred last
    M.sweep()
    assert _all_for_fault(space) == {keyed: "DONE", later: "DEFERRED"}
