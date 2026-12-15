"""The briefing says what is really happening to a repair (owner, 13 December 2026).

For six days the 13 December briefing said "still failing ... in repair: miles is
on it" about five faults while no overnight work ran: "on it" was said whenever a
repair task existed. The task ledger records the task's state, who holds it now
(`holder`) and who has worked on it (`worker`). The overnight runner releases a
task whenever an attempt ends, so outside a live run nobody holds anything: the
state is read first (review of #488, 13 December).

Done when the line, for a repair task in the task ledger, says:
- REVIEW: a fix waits for the owner's review;
- WAITING: what it waits for;
- DONE, CANCELLED or DEFERRED while the check still fails: the task was closed;
- held: the holder's own name is on it (not the assignee's);
- worked on and let go: who tried, and that nobody holds it;
- never picked up: assigned, nobody has picked it up;
- not in a readable ledger: no repair task exists;
and only an unreadable ledger keeps the old line.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import morning_repair as M  # noqa: E402

F = {"id": "v2-egress", "kind": "v2", "title": "v2-verify: egress", "item": "T-1", "assignee": "miles"}


@pytest.fixture(autouse=True)
def _no_pull_request(monkeypatch):
    monkeypatch.setattr(M, "_pull_request", lambda iid: (True, ""))
    monkeypatch.setattr(M, "_dead_lettered", lambda iid: False)


def _task(**kw):
    return {"id": "T-1", "state": "TODO", "holder": None, "worker": None, **kw}


@pytest.mark.parametrize("task,expected", [
    (_task(), "assigned to miles; nobody has picked it up yet"),
    (_task(worker="miles@dayshift"), "miles tried and let it go; nobody holds it now"),
    (_task(holder="miles@dayshift", worker="miles@dayshift"), "in repair: miles is on it"),
    (_task(holder="tris@hermes", worker="tris@hermes"), "in repair: tris is on it"),
    (_task(state="REVIEW", worker="tris@legacy"), "a fix is waiting for your review"),
    (_task(state="WAITING", worker="miles@dayshift",
           waiting_for="approval: a person sets APPROVED_BY on the plan"),
     "waiting for: approval: a person sets APPROVED_BY on the plan"),
    (_task(state="CANCELLED"), "the repair task was closed (CANCELLED) but the check still fails"),
    (_task(state="DONE", worker="miles@dayshift"), "the repair task was closed (DONE) but the check still fails"),
    # review round 2: a task the runner holds for a person, and one reopened after a fix
    (_task(worker="miles@dayshift", attempt="interrupted"),
     "held for you: miles's last run ended without a result (interrupted); clear it to let the runner try again"),
    (_task(worker="miles@dayshift", reopened="2026-12-13", reopened_after="miles"),
     "reopened: the fault came back after miles's fix"),
    # round 3: once another agent has tried, the line is about that attempt
    (_task(worker="tris@hermes", reopened="2026-12-13", reopened_after="miles"),
     "tris tried and let it go; nobody holds it now"),
])
def test_the_line_follows_the_task_in_the_ledger(monkeypatch, task, expected):
    monkeypatch.setattr(M, "_repair_task", lambda iid: ("found", task))
    assert M._needs(dict(F)) == expected


def test_a_task_missing_from_a_readable_ledger_is_said(monkeypatch):
    monkeypatch.setattr(M, "_repair_task", lambda iid: ("missing", None))
    assert M._needs(dict(F)) == "assigned to miles, but no repair task for it is in the task ledger"


def test_only_an_unreadable_ledger_keeps_the_old_line(monkeypatch):
    monkeypatch.setattr(M, "_repair_task", lambda iid: ("unreadable", None))
    assert M._needs(dict(F)) == "in repair: miles is on it"


def test_the_task_is_read_from_the_task_ledger(monkeypatch, tmp_path):
    import taskledger
    space = tmp_path / "space"
    space.mkdir()
    monkeypatch.setattr("jobs.autofix._space", lambda root: space)
    monkeypatch.setattr(taskledger, "switched", lambda sp: True)
    monkeypatch.setattr(taskledger, "state_of",
                        lambda sp: ({"T-1": {"id": "T-1", "holder": None, "worker": None, "state": "TODO"}}, []))
    assert M._repair_task("T-1")[0] == "found"
    assert M._repair_task("T-2") == ("missing", None)

    def boom(sp):
        raise OSError("unreadable")
    monkeypatch.setattr(taskledger, "state_of", boom)
    assert M._repair_task("T-1") == ("unreadable", None)
    monkeypatch.setattr(taskledger, "switched", lambda sp: False)
    assert M._repair_task("T-1") == ("unreadable", None)
