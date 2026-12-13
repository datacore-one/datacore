"""One fault, one open item (owner, 2026-11-05).

"A check reports and alerts. It does not create a new task per failure per day,
and a repair closes itself when its re-check passes. Repair work must not crowd
out the owner's requests in an agent's queue."

Seen on 2026-11-05: Miles held 14 claimed repair items from the 04 Nov sweep
alone, each named repair-<fault>-<date>, beside the copies from earlier nights.
In the task ledger a repair is the one task under the key repair:<fault>.
"""
import json
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import morning_repair as M  # noqa: E402
import taskledger  # noqa: E402

V2 = {"id": "v2-hash-chains", "kind": "v2", "title": "v2-verify: hash chains", "evidence": "FAIL"}


def run_sweep(tmp_path, monkeypatch, findings=(V2,)):
    space = tmp_path / "space"
    (space / ".datacore").mkdir(parents=True, exist_ok=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "winston@box")
    monkeypatch.setattr(M, "STATE", tmp_path / "state")
    monkeypatch.setattr(M, "FRAGMENTS", tmp_path / "frag")
    monkeypatch.setattr(M, "pull_latest", lambda: "ok")
    monkeypatch.setattr(M, "remediate", lambda f: "")
    monkeypatch.setattr(M, "findings", lambda run_v2=True: [dict(f) for f in findings])
    monkeypatch.setattr(M, "_alert_group", lambda t: None)
    monkeypatch.setattr(M, "_repairer", lambda: "miles")   # CI has no private principals registry
    import actor_identity
    monkeypatch.setattr(actor_identity, "this_actor", lambda: "winston")
    import jobs.autofix
    monkeypatch.setattr(jobs.autofix, "_space", lambda root: space)
    return space


def _repairs(space):
    return {t["key"]: t for t in taskledger.state_of(space)[0].values() if str(t.get("key") or "").startswith("repair:")}


def _file(space, fault, state="TODO"):
    led = taskledger.Ledger(space, "winston@box")
    tid = led.add(f"Repair: {fault}", key=f"repair:{fault}", fault=fault)
    if state != "TODO":
        led.set(tid, state=state)
    return tid


def test_a_fault_with_an_open_repair_task_gets_no_new_one(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch)
    tid = _file(space, "v2-hash-chains", "NEXT")
    M.sweep()
    assert list(_repairs(space)) == ["repair:v2-hash-chains"]
    day = M.datetime.now(M.timezone.utc).date().isoformat()
    swept = json.loads((tmp_path / "state" / f"{day}.json").read_text())["findings"]
    assert swept[0]["item"] == tid


def test_a_new_fault_gets_one_task_under_its_key_with_its_fault(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch)
    M.sweep()
    [(key, task)] = _repairs(space).items()
    assert key == "repair:v2-hash-chains"
    assert task["fault"] == "v2-hash-chains" and task["assignee"] == "miles"
    M.sweep()  # a second sweep the same night adds nothing
    assert len(_repairs(space)) == 1


def test_a_reused_task_does_not_spend_the_nights_budget(tmp_path, monkeypatch):
    many = [dict(V2, id=f"f{n}", title=f"fault {n}") for n in range(M.MAX_ITEMS + 3)]
    space = run_sweep(tmp_path, monkeypatch, findings=many)
    for n in range(1, M.MAX_ITEMS + 3):
        _file(space, f"f{n}")
    before = set(_repairs(space))
    M.sweep()
    assert set(_repairs(space)) - before == {"repair:f0"}


def test_the_recheck_closes_the_open_task_of_a_fault_that_cleared(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch)
    tid = _file(space, "v2-hash-chains", "NEXT")
    M.sweep()
    monkeypatch.setattr(M, "findings", lambda run_v2=True: [])      # cleared by 03:30
    M.recheck()
    task = taskledger.state_of(space)[0][tid]
    assert task["state"] == "DONE"
    assert "re-check" in task["closed_reason"]


def test_a_fault_still_red_keeps_its_task_open(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch)
    tid = _file(space, "v2-hash-chains", "NEXT")
    M.sweep()
    M.recheck()
    assert taskledger.state_of(space)[0][tid]["state"] == "NEXT"


def test_a_repair_space_not_on_the_task_ledger_files_nothing_and_says_why(tmp_path, monkeypatch):
    space = run_sweep(tmp_path, monkeypatch)
    (space / ".datacore" / "ledger-phase").unlink()
    f = dict(V2, assignee=None)
    assert M.delegate(f, "2026-12-06") == ""
    assert "task ledger" in f["delegation_error"]
    assert not (space / "ledger").exists()
