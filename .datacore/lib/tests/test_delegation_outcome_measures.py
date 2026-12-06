"""Two outcome measures, read from the task ledger, reported daily.

Audit 2026-11-15, section 5: about 45 promises covered ledger and orchestration
mechanisms and about four covered the outcome, so the area could be all green
while delegation did not work. These two say whether it works:

  * of the work delegated to agents in the last 7 days that has had a day to
    run, what share was finished or closed by a person;
  * does each space's task list match the ledger.

A task is a delegation once it is assigned to an agent (owner, 2026-11-15).
Ported to the task ledger when the old ledger was deleted (6 December 2026).
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import delegation_watch as dw

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_delegation_watch import Space  # noqa: E402

HOUR = 3_600_000
DAY = 24 * HOUR
NOW = int(datetime(2026, 11, 15, 12, tzinfo=timezone.utc).timestamp() * 1000)


def _agent(name):
    return "human" if name == "owner" else "agent"


def _space(tmp_path, *specs):
    """specs: (id, status, created ms ago[, assignee]). Status: created, claimed, completed, verified, closed
    (cancelled by a person) or gave_up (held for a person after its check failed)."""
    sp = Space(tmp_path / "2-team")
    for iid, status, ago, *who in specs:
        kw = {"assignee": who[0] if who else "miles", "created": NOW - ago}
        if status == "closed":
            sp.task(iid, status="cancelled", **kw)
        elif status == "gave_up":
            sp.task(iid, status="waiting", waiting_for="a person: the check failed 3 times: boom", **kw)
        else:
            sp.task(iid, status=status, **kw)
    return {"2-team": sp.tasks()}


def test_the_share_counts_finished_and_closed_work_over_what_had_a_day_to_run(tmp_path):
    folded = _space(tmp_path, ("done-1", "completed", 3 * DAY), ("done-2", "verified", 2 * DAY),
                    ("closed-by-a-person", "closed", 4 * DAY), ("gave-up", "gave_up", 4 * DAY),
                    ("still-open", "created", 2 * DAY), ("stuck", "claimed", 5 * DAY))
    m = dw.outcomes(folded, now_ms=NOW, kind_of=_agent)
    assert (m["total"], m["finished"], m["closed"], m["gave_up"], m["open"]) == (6, 2, 1, 1, 2)
    assert m["share"] == 0.5
    assert [o["id"] for o in m["not_done"]] == ["gave-up", "still-open", "stuck"]


def test_work_younger_than_a_day_or_older_than_the_window_is_not_judged(tmp_path):
    folded = _space(tmp_path, ("too-new", "created", 3 * HOUR), ("too-old", "created", 9 * DAY),
                    ("in-window", "completed", 2 * DAY))
    m = dw.outcomes(folded, now_ms=NOW, kind_of=_agent)
    assert (m["total"], m["finished"]) == (1, 1) and m["share"] == 1.0


def test_the_owners_own_tasks_and_the_unassigned_backlog_are_not_delegations(tmp_path):
    folded = _space(tmp_path, ("mine", "created", 2 * DAY, "owner"), ("backlog", "created", 2 * DAY, None),
                    ("assigned", "created", 2 * DAY, "miles"))
    m = dw.outcomes(folded, now_ms=NOW, kind_of=_agent)
    assert m["total"] == 1 and [o["id"] for o in m["not_done"]] == ["assigned"]


def test_no_delegations_is_said_not_scored(tmp_path):
    m = dw.outcomes(_space(tmp_path), now_ms=NOW, kind_of=_agent)
    assert m["total"] == 0 and m["share"] is None
    assert "no delegated work" in dw.outcome_lines(m, {"ok": [], "differs": {}, "unchecked": {}})[0]


def test_the_task_list_measure_names_the_spaces_that_differ(tmp_path):
    for name in ("1-a", "2-b", "3-c"):
        Space(tmp_path / name)

    def check(space, out):
        if space.name == "2-b":
            out("lost: x is live in the ledger and missing from the list")
            out("FAIL 2-b 10 task(s), 1 lost, 0 doubled")
            return 1
        if space.name == "3-c":
            raise OSError("list unreadable")
        out(f"OK {space.name} 4 task(s), 0 lost, 0 doubled")
        return 0
    lists = dw.task_lists(tmp_path, check=check, spaces=[tmp_path / n for n in ("1-a", "2-b", "3-c")])
    assert lists["ok"] == ["1-a"]
    assert lists["differs"] == {"2-b": "FAIL 2-b 10 task(s), 1 lost, 0 doubled"}
    assert "3-c" in lists["unchecked"] and "OSError" in lists["unchecked"]["3-c"]


def test_the_report_is_two_plain_lines_a_contract_can_read():
    m = {"total": 40, "finished": 28, "closed": 3, "gave_up": 4, "open": 5, "share": 31 / 40, "days": 7,
         "not_done": []}
    lists = {"ok": ["1-a", "3-c"], "differs": {"2-b": "FAIL 2-b 10 task(s), 1 lost, 0 doubled"}, "unchecked": {}}
    a, b = dw.outcome_lines(m, lists)
    assert a == "delegations 7d: 31 of 40 finished or closed by a person (78%); 4 given up, 5 still open"
    assert b == "task lists: 2 of 3 match the ledger; differs: 2-b (1 lost, 0 doubled)"
