"""delegate() reuses any existing open repair task for a finding across days.

Acceptance test for audit 2026-10-17, section 3 item 3: a finding that fails
on N consecutive days must accumulate ONE open repair task, not one per day.
In the task ledger that task is the one under the key repair:<fault>.
"""
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
for p in (LIB, LIB / "jobs"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import morning_repair as M  # noqa: E402
import taskledger  # noqa: E402

FINDING = {"id": "v2-egress-declared", "kind": "v2", "title": "v2-verify: egress declared"}


def _make_space(root, monkeypatch):
    space = root / "2-datacore"
    (space / ".datacore").mkdir(parents=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    monkeypatch.setattr(M, "ROOT", root)
    monkeypatch.setattr("actor_identity.this_actor", lambda *a, **k: "miles")
    monkeypatch.setattr(M, "_repairer", lambda: "miles")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "miles@dayshift")
    return space


def _repairs(space):
    return [t for t in taskledger.state_of(space)[0].values() if str(t.get("key") or "").startswith("repair:")]


def test_delegate_still_creates_when_no_prior_task(tmp_path, monkeypatch):
    """Baseline: with no prior repair task, delegate() files one under the fault's key."""
    space = _make_space(tmp_path, monkeypatch)
    tid = M.delegate(dict(FINDING), "2026-10-16")
    [task] = _repairs(space)
    assert tid == task["id"] and task["key"] == "repair:v2-egress-declared"
    assert task["assignee"] == "miles" and task["fault"] == "v2-egress-declared"


def test_delegate_reuses_existing_open_task_on_second_day(tmp_path, monkeypatch):
    """A finding already open in the ledger must not generate a second task."""
    space = _make_space(tmp_path, monkeypatch)
    day1 = M.delegate(dict(FINDING), "2026-10-16")
    day2 = M.delegate(dict(FINDING), "2026-10-17")
    assert day2 == day1, f"expected day-2 delegate() to reuse the live day-1 task {day1!r}, got {day2!r}"
    assert len(_repairs(space)) == 1


def test_a_declined_repair_is_not_filed_again(tmp_path, monkeypatch):
    space = _make_space(tmp_path, monkeypatch)
    day1 = M.delegate(dict(FINDING), "2026-10-16")
    taskledger.Ledger(space, "owner@mac").set(day1, state="CANCELLED")
    assert M.delegate(dict(FINDING), "2026-10-17") == day1
    assert len(_repairs(space)) == 1
