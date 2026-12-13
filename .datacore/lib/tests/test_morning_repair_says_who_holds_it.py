"""The briefing says who is really on a repair (owner, 13 December 2026).

For six days the 13 December briefing said "still failing ... in repair: miles is
on it" about five faults, while no overnight work ran at all: the repair tasks sat
in the task ledger with nobody holding them. "On it" was said whenever a repair
task existed. The task ledger records who holds a task (`holder`) and who has
worked on it (`worker`), so the line can say what is true.

Done when: a repair task nobody has picked up reads "assigned to <who>; nobody has
picked it up yet", one that was worked on and let go reads "... tried and let it
go; nobody holds it now", one held reads "in repair: <who> is on it", and when the
ledger cannot be read the old wording stays with its "could not tell" note.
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


@pytest.mark.parametrize("task,expected", [
    ({"holder": None, "worker": None}, "assigned to miles; nobody has picked it up yet"),
    ({"holder": None, "worker": "miles"}, "assigned to miles, who tried and let it go; nobody holds it now"),
    ({"holder": "miles", "worker": "miles"}, "in repair: miles is on it"),
])
def test_the_line_follows_who_holds_the_repair(monkeypatch, task, expected):
    monkeypatch.setattr(M, "_repair_task", lambda iid: dict(task, state="TODO"))
    assert M._needs(dict(F)) == expected


def test_an_unreadable_ledger_keeps_the_old_line(monkeypatch):
    monkeypatch.setattr(M, "_repair_task", lambda iid: None)
    assert M._needs(dict(F)) == "in repair: miles is on it"


def test_the_task_is_read_from_the_task_ledger(monkeypatch, tmp_path):
    import taskledger
    space = tmp_path / "space"
    space.mkdir()
    monkeypatch.setattr("jobs.autofix._space", lambda root: space)
    monkeypatch.setattr(taskledger, "switched", lambda sp: True)
    monkeypatch.setattr(taskledger, "state_of",
                        lambda sp: ({"T-1": {"id": "T-1", "holder": None, "worker": None, "state": "TODO"}}, []))
    assert M._repair_task("T-1")["holder"] is None
    assert M._repair_task("T-2") is None
