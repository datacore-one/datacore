"""Tests for delegation.py (DIP draft "Delegation"), written from the sandbox SPEC.md before the code (fat-loss step 3).

Every test builds real task ledgers (taskledger.Ledger) in a temporary folder; nothing live is read or written.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest


import taskledger as L  # noqa: E402
import delegation as D  # noqa: E402

H = 3600
T0 = 1_800_000_000  # epoch seconds; 2027-01-15


def iso(t):
    import datetime
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()


PEOPLE = {"gregor"}
AGENTS = {"miles": ["team-space"], "tris": [], "winston": [], "data": []}


def is_person(actor):
    return actor in PEOPLE


class Space:
    """A space folder with a task ledger, written at chosen times."""

    def __init__(self, root, name="2-datacore", delegation=True):
        self.path = Path(root) / name
        (self.path / ".datacore").mkdir(parents=True)
        (self.path / ".datacore" / "ledger-phase").write_text("taskledger\n")
        if delegation:  # the space's switch to this code (step 11); without it the old code keeps the space
            (self.path / ".datacore" / "delegation-phase").write_text("delegation\n")
        self.t = T0

    def led(self, writer, at=None):
        t = self.t if at is None else at
        return L.Ledger(self.path, writer, clock=lambda: iso(t))

    def add(self, writer, title, at=None, **fields):
        return self.led(writer, at).add(title, **fields)

    def set(self, writer, task, at=None, **fields):
        return self.led(writer, at).set(task, **fields)

    def claim(self, writer, task, at=None):
        return self.led(writer, at).claim(task)

    def release(self, writer, task, at=None):
        return self.led(writer, at).release(task)

    def run_record(self, writer, at=None, **data):
        t = self.t if at is None else at
        L.Log(self.path, writer, clock=lambda: iso(t)).write("run", data)

    def files(self):
        return {p: p.read_bytes() for p in sorted(self.path.rglob("*")) if p.is_file()}


@pytest.fixture
def root(tmp_path):
    return tmp_path


def scan(root, now, **kw):
    return D.scan(D.read_all(root, fetch=False), now=now, is_person=is_person, **kw)


def kinds(found):
    return sorted((f["kind"], f["title"]) for f in found)


# ── the one check: five kinds of finding ─────────────────────────────────────

def test_a_task_for_an_agent_not_picked_up_after_the_grace_is_a_finding(root):
    s = Space(root)
    s.add("winston@box", "late", assignee="miles", state="NEXT")
    s.add("winston@box", "fresh", assignee="miles", state="NEXT", at=T0 + 3 * H)
    found, errors = scan(root, T0 + 3 * H)
    assert kinds(found) == [("not_picked_up", "late")] and errors == {}


def test_a_scheduled_task_counts_from_its_date(root):
    s = Space(root)
    s.add("winston@box", "later", assignee="miles", scheduled="2027-02-01")
    assert scan(root, T0 + 3 * H)[0] == []


def test_a_task_assigned_to_a_person_is_never_a_finding(root):
    s = Space(root)
    s.add("winston@box", "mine", assignee="gregor", state="NEXT", tags=["AI"])
    tid = s.add("winston@box", "claimed by me", assignee="gregor")
    s.claim("gregor@mac", tid)
    assert scan(root, T0 + 30 * H)[0] == []


def test_claimed_and_unfinished_for_a_day_is_stuck(root):
    s = Space(root)
    tid = s.add("winston@box", "long", assignee="miles")
    s.claim("miles@dayshift", tid, at=T0 + H)
    assert kinds(scan(root, T0 + 20 * H)[0]) == []
    assert kinds(scan(root, T0 + 26 * H)[0]) == [("stuck", "long")]


def test_a_task_the_runner_holds_for_a_person_is_named_with_the_runs_reason(root):
    s = Space(root)
    tid = s.add("winston@box", "unknown outcome", assignee="miles")
    s.claim("miles@dayshift", tid)
    s.set("miles@dayshift", tid, attempt="run-1")
    s.release("miles@dayshift", tid)
    s.run_record("miles@dayshift", run="run-1", tasks=[{"task": tid, "outcome": "held", "why": "usage limit: 402"}],
                 sat_out=False, stopped="usage limit")
    found = scan(root, T0 + H)[0]
    assert kinds(found) == [("held", "unknown outcome")]
    assert "usage limit: 402" in found[0]["detail"]


def test_three_failed_checks_is_given_up(root):
    s = Space(root)
    tid = s.add("winston@box", "never passes", assignee="miles")
    s.set("miles@dayshift", tid, state="WAITING", failures=3, waiting_for="a person: the check failed 3 times (exit 1)")
    assert kinds(scan(root, T0 + H)[0]) == [("gave_up", "never passes")]


def test_agent_work_addressed_to_nobody_after_the_grace(root):
    s = Space(root)
    s.add("winston@box", "orphan", tags=["AI"], state="NEXT")
    s.add("winston@box", "owner task, no tag", state="NEXT")
    assert kinds(scan(root, T0 + H)[0]) == []
    assert kinds(scan(root, T0 + 3 * H)[0]) == [("no_assignee", "orphan")]


def test_a_space_the_runner_holds_for_a_person_is_one_finding(root):
    s = Space(root)
    s.run_record("miles@dayshift", run="run-2", tasks=[], sat_out=True,
                 why_sat_out="held for a person: commits on main outside the ledger")
    found = scan(root, T0 + H)[0]
    assert [f["kind"] for f in found] == ["space_held"] and "commits on main" in found[0]["detail"]
    s.run_record("miles@dayshift", at=T0 + 2 * H, run="run-3", tasks=[], sat_out=False)
    assert scan(root, T0 + 3 * H)[0] == []


def test_closed_tasks_and_reviews_are_not_findings(root):
    s = Space(root)
    a = s.add("winston@box", "done", assignee="miles")
    s.set("miles@dayshift", a, state="REVIEW")
    b = s.add("winston@box", "cancelled", assignee="miles")
    s.set("gregor@mac", b, state="CANCELLED")
    assert scan(root, T0 + 30 * H)[0] == []


def test_an_unreadable_space_is_named_and_the_others_are_still_scanned(root):
    good = Space(root, "2-datacore")
    good.add("winston@box", "late", assignee="miles")
    bad = Space(root, "5-plur")
    (bad.path / "ledger").mkdir()
    (bad.path / "ledger" / "x@y.jsonl").write_text("not json\n")
    (bad.path / "ledger" / "nope").mkdir()  # and a folder where a file should be
    states = D.read_all(root, fetch=False, reader=lambda p: (_ for _ in ()).throw(OSError("disk")) if "plur" in str(p)
                        else D.read_space(p, fetch=False))
    found, errors = D.scan(states, now=T0 + 3 * H, is_person=is_person)
    assert kinds(found) == [("not_picked_up", "late")]
    assert list(errors) == ["5-plur"] and "disk" in errors["5-plur"]


def test_a_space_not_on_the_task_ledger_is_not_read(root):
    s = Space(root, "10-nowva")
    (s.path / ".datacore" / "ledger-phase").write_text("old\n")
    assert D.read_all(root, fetch=False) == {}


# ── told once ────────────────────────────────────────────────────────────────

def test_each_finding_is_told_once_and_once_more_when_it_clears(root, tmp_path):
    state, sent = tmp_path / "told.json", []
    f = [{"space": "2-datacore", "id": "a", "kind": "stuck", "title": "long", "assignee": "miles", "detail": "x"}]
    r1 = D.tell(f, state_path=state, send=lambda t, to: sent.append((to, t)) or True)
    r2 = D.tell(f, state_path=state, send=lambda t, to: sent.append((to, t)) or True)
    r3 = D.tell([], state_path=state, send=lambda t, to: sent.append((to, t)) or True)
    assert (len(r1["told"]), len(r2["told"]), len(r3["cleared"])) == (1, 0, 1)
    assert [to for to, _ in sent] == ["alerts", "alerts"] and "cleared" in sent[1][1]


def test_an_undelivered_message_is_not_recorded_and_the_next_run_retries(root, tmp_path):
    state = tmp_path / "told.json"
    f = [{"space": "2-datacore", "id": "a", "kind": "stuck", "title": "long", "assignee": "miles", "detail": "x"}]
    r1 = D.tell(f, state_path=state, send=lambda t, to: False)
    r2 = D.tell(f, state_path=state, send=lambda t, to: True)
    assert r1["unsent"] and not r1["told"] and r2["told"]


def test_a_new_kind_for_the_same_task_is_told(root, tmp_path):
    state, sent = tmp_path / "told.json", []
    base = {"space": "2-datacore", "id": "a", "title": "t", "assignee": "miles", "detail": "x"}
    D.tell([{**base, "kind": "stuck"}], state_path=state, send=lambda t, to: sent.append(t) or True)
    D.tell([{**base, "kind": "gave_up"}], state_path=state, send=lambda t, to: sent.append(t) or True)
    assert len(sent) == 3  # stuck told, gave_up told, stuck cleared


# ── the owner's requests ─────────────────────────────────────────────────────

def stages(root, now, tmp_path, sent=None):
    sent = [] if sent is None else sent
    r = D.report_requests(D.read_all(root, fetch=False), now=now,
                          state_path=tmp_path / "req.json", send=lambda t, to: sent.append((to, t)) or True)
    return r, sent


def test_who_has_it_is_told_at_first_sight_in_the_owners_chat(root, tmp_path):
    s = Space(root)
    s.add("winston@box", "write the note", assignee="tris", asked_by="gregor")
    r, sent = stages(root, T0 + 600, tmp_path)
    assert len(sent) == 1 and sent[0][0] == "owner" and "Tris has it" in sent[0][1]
    r, sent2 = stages(root, T0 + 1200, tmp_path)
    assert sent2 == []


def test_a_request_not_taken_after_the_grace_is_told_once(root, tmp_path):
    s = Space(root)
    s.add("winston@box", "write the note", assignee="tris", asked_by="gregor")
    stages(root, T0 + 600, tmp_path)
    r, sent = stages(root, T0 + 3 * H, tmp_path)
    assert len(sent) == 1 and "Not picked up" in sent[0][1]


def test_a_request_waiting_for_approval_says_so(root, tmp_path):
    s = Space(root)
    tid = s.add("winston@box", "write the note", assignee="tris", asked_by="gregor")
    s.set("tris@hermes", tid, state="WAITING", plan="do x", waiting_for="approval: a person sets APPROVED_BY")
    r, sent = stages(root, T0 + 600, tmp_path)
    assert "waiting for your approval" in sent[0][1]


def test_each_failed_attempt_is_told_with_its_reason(root, tmp_path):
    s = Space(root)
    tid = s.add("winston@box", "write the note", assignee="tris", asked_by="gregor")
    s.set("tris@hermes", tid, failures=1)
    s.run_record("tris@hermes", run="r1", tasks=[{"task": tid, "outcome": "failed", "why": "no file"}], sat_out=False)
    r, sent = stages(root, T0 + 600, tmp_path)
    assert any("attempt 1 failed" in t and "no file" in t for _, t in sent)


def test_done_and_checked_only_after_its_own_check_or_a_confirmation(root, tmp_path):
    s = Space(root)
    a = s.add("winston@box", "with check", assignee="tris", asked_by="gregor", check="test -f x")
    b = s.add("winston@box", "no check", assignee="data", asked_by="gregor")
    for w, t in (("tris@hermes", a), ("data@claw", b)):
        s.claim(w, t)
        s.set(w, t, state="REVIEW")
        s.release(w, t)
    r, sent = stages(root, T0 + 600, tmp_path)
    text = "\n".join(t for _, t in sent)
    assert "Done by Tris, checked by its check" in text
    assert "Done by Data, not yet checked by someone else" in text
    s.set("gregor@mac", b, state="DONE")
    r, sent = stages(root, T0 + 700, tmp_path)
    assert any("confirmed by Gregor" in t for _, t in sent)


def test_a_request_unchecked_a_day_after_it_was_asked_is_told(root, tmp_path):
    s = Space(root)
    tid = s.add("winston@box", "no check", assignee="data", asked_by="gregor")
    s.claim("data@claw", tid)
    s.set("data@claw", tid, state="REVIEW")
    stages(root, T0 + 600, tmp_path)
    r, sent = stages(root, T0 + 25 * H, tmp_path)
    assert any("24 h and not checked" in t for _, t in sent)


def test_requests_undelivered_are_retried(root, tmp_path):
    s = Space(root)
    s.add("winston@box", "write the note", assignee="tris", asked_by="gregor")
    r = D.report_requests(D.read_all(root, fetch=False), now=T0 + 600,
                          state_path=tmp_path / "req.json", send=lambda t, to: False)
    assert r["unsent"]
    r, sent = stages(root, T0 + 700, tmp_path)
    assert len(sent) == 1


# ── who has what, and the weekly outcome ─────────────────────────────────────

def test_who_lists_open_agent_work_by_agent_and_skips_people(root):
    s = Space(root)
    s.add("winston@box", "a", assignee="miles")
    tid = s.add("winston@box", "b", assignee="miles")
    s.claim("miles@dayshift", tid)
    s.add("winston@box", "c", assignee="gregor")
    s.add("winston@box", "later", assignee="tris", scheduled="2027-02-01")
    rows = D.who(D.read_all(root, fetch=False), now=T0 + H, is_person=is_person)
    assert sorted((r["assignee"], r["status"]) for r in rows) == [("miles", "claimed"), ("miles", "waiting"),
                                                                   ("tris", "waiting")]
    assert "due in" in D.who_text(rows, {})


def test_the_weekly_outcome_counts_work_that_had_a_day_to_run(root):
    s = Space(root)
    a = s.add("winston@box", "done", assignee="miles", at=T0 - 3 * 24 * H)
    s.set("miles@dayshift", a, state="REVIEW", at=T0 - 2 * 24 * H)
    s.add("winston@box", "open", assignee="miles", at=T0 - 3 * 24 * H)
    b = s.add("winston@box", "dropped", assignee="tris", at=T0 - 3 * 24 * H)
    s.set("gregor@mac", b, state="CANCELLED", at=T0 - 2 * 24 * H)
    s.add("winston@box", "too new", assignee="miles", at=T0 - H)
    s.add("winston@box", "mine", assignee="gregor", at=T0 - 3 * 24 * H)
    m = D.outcomes(D.read_all(root, fetch=False), now=T0, is_person=is_person)
    assert (m["finished"], m["closed"], m["open"], m["total"]) == (1, 1, 1, 3)
    assert D.outcome_line(m).startswith("delegations 7d: 2 of 3 finished or closed by a person (67%)")
    assert D.outcome_line({**m, "total": 0}).startswith("delegations 7d: no delegated work had a day to run")


# ── reads only ───────────────────────────────────────────────────────────────

def test_check_who_and_outcomes_leave_every_ledger_file_unchanged(root, tmp_path, monkeypatch):
    s = Space(root)
    s.add("winston@box", "late", assignee="miles", asked_by="gregor")
    before = s.files()
    for cmd in (["check"], ["who"], ["outcomes"]):
        rc = D.main([*cmd, "--root", str(root), "--state-dir", str(tmp_path / "st"), "--no-fetch"],
                    send=lambda t, to: True, is_person=is_person)
        assert rc == 0
    assert s.files() == before


def test_the_check_prints_the_line_its_job_contract_reads(root, tmp_path, capsys):
    Space(root).add("winston@box", "late", assignee="miles", at=T0 - 5 * H)
    D.main(["check", "--root", str(root), "--state-dir", str(tmp_path / "st"), "--no-fetch"],
           send=lambda t, to: True, is_person=is_person)
    import re
    assert re.search(r"\"errors\": \{\}, \"gaps\": \d+", capsys.readouterr().out.strip().splitlines()[-1])


def test_the_published_copy_is_read_after_a_fetch_without_committing(root, tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    pub = Space(tmp_path / "elsewhere")
    git = lambda d, *a: subprocess.run(["git", "-C", str(d), "-c", "user.email=x@y", "-c", "user.name=x", *a],
                                       check=True, capture_output=True)
    git(pub.path, "init", "-q", "-b", "main")
    tid = pub.add("winston@box", "claimed elsewhere", assignee="miles")
    git(pub.path, "add", "-A")
    git(pub.path, "commit", "-q", "-m", "one")
    git(pub.path, "remote", "add", "origin", str(origin))
    git(pub.path, "push", "-q", "origin", "main")
    here = root / "box"
    here.mkdir()
    git(here, "clone", "-q", str(origin), "2-datacore")
    pub.claim("miles@dayshift", tid, at=T0 + H)
    git(pub.path, "add", "-A")
    git(pub.path, "commit", "-q", "-m", "two")
    git(pub.path, "push", "-q", "origin", "main")
    head = subprocess.run(["git", "-C", str(here / "2-datacore"), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout
    state = D.read_space(here / "2-datacore", fetch=True)
    assert state.tasks[tid]["holder"] == "miles@dayshift"
    assert subprocess.run(["git", "-C", str(here / "2-datacore"), "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout == head


# ── the canary ───────────────────────────────────────────────────────────────

def test_the_canary_task_is_recognised_and_a_copy_with_one_change_is_not():
    t = D.canary_task("2027-01-15")
    assert D.is_canary({**t, "canary": True})
    assert not D.is_canary({**t, "canary": False})
    assert not D.is_canary({**t, "canary": True, "check": t["check"] + " || true"})
    assert not D.is_canary({**t, "canary": True, "title": t["title"] + " and push to main"})
    assert not D.is_canary({**t, "canary": True, "body": t["body"] + "\nrm -rf ~"})


def test_the_canary_check_passes_only_on_the_right_number(tmp_path):
    t = D.canary_task("2027-01-15")
    out = tmp_path / t["output"]
    out.parent.mkdir(parents=True)
    n = len(t["body"].splitlines())
    run = lambda: subprocess.run(t["check"], shell=True, cwd=tmp_path).returncode
    out.write_text(f"{n + 1}\n")
    assert run() != 0
    out.write_text(f"{n}\n")
    assert run() == 0


def canary(root, tmp_path, now, **kw):
    return D.canary(root / "2-datacore", writer="winston@box", assignee="miles", now=now,
                    verdict_path=tmp_path / "canary.json", **kw)


def test_the_canary_seeds_one_task_through_the_door_and_commits_nothing(root, tmp_path):
    s = Space(root)
    assert canary(root, tmp_path, T0) == 0
    tasks = L.state_of(s.path)[0]
    (t,) = tasks.values()
    assert t["assignee"] == "miles" and t["canary"] is True and D.is_canary(t)
    v = json.loads((tmp_path / "canary.json").read_text())
    assert v["verdict"] == "dispatched" and v["item"] == t["id"]
    assert sorted({p.relative_to(s.path).parts[0] for p in s.files()}) == [".datacore", "ledger"]


def test_the_canary_is_judged_before_another_is_seeded_and_confirmed_done(root, tmp_path):
    s = Space(root)
    canary(root, tmp_path, T0)
    (tid,) = L.state_of(s.path)[0]
    assert canary(root, tmp_path, T0 + H) == 0  # in flight: nothing new
    assert len(L.state_of(s.path)[0]) == 1
    s.claim("miles@dayshift", tid, at=T0 + 2 * H)
    s.set("miles@dayshift", tid, state="REVIEW", at=T0 + 2 * H)
    s.release("miles@dayshift", tid, at=T0 + 2 * H)
    assert canary(root, tmp_path, T0 + 24 * H) == 0
    tasks = L.state_of(s.path)[0]
    assert tasks[tid]["state"] == "DONE" and len(tasks) == 2  # confirmed, and the next one seeded
    assert json.loads((tmp_path / "canary.json").read_text())["verdict"] == "dispatched"


def test_a_canary_past_its_budget_is_failed_and_not_replaced(root, tmp_path):
    s = Space(root)
    canary(root, tmp_path, T0)
    assert canary(root, tmp_path, T0 + 21 * H) == 1
    assert json.loads((tmp_path / "canary.json").read_text())["verdict"] == "failed"
    assert len(L.state_of(s.path)[0]) == 1
    assert canary(root, tmp_path, T0 + 45 * H) == 0  # the run after that starts fresh
    assert len(L.state_of(s.path)[0]) == 2


def test_the_canary_never_confirms_a_task_it_did_itself(root, tmp_path):
    s = Space(root)
    canary(root, tmp_path, T0)
    (tid,) = L.state_of(s.path)[0]
    s.claim("winston@box", tid)
    s.set("winston@box", tid, state="REVIEW")
    canary(root, tmp_path, T0 + 24 * H)
    assert L.state_of(s.path)[0][tid]["state"] == "REVIEW"


# ── wake ─────────────────────────────────────────────────────────────────────

def test_wake_moves_only_deferred_tasks_whose_date_has_come(root):
    s = Space(root)
    due = s.add("gregor@mac", "due", state="DEFERRED", scheduled="2027-01-10")
    later = s.add("gregor@mac", "later", state="DEFERRED", scheduled="2027-02-10")
    undated = s.add("gregor@mac", "undated", state="DEFERRED")
    other = s.add("gregor@mac", "todo", state="TODO", scheduled="2027-01-01")
    woken = D.wake(s.path, writer="winston@box", today="2027-01-15")
    tasks = L.state_of(s.path)[0]
    assert [w["id"] for w in woken] == [due]
    assert (tasks[due]["state"], tasks[later]["state"], tasks[undated]["state"], tasks[other]["state"]) == \
        ("TODO", "DEFERRED", "DEFERRED", "TODO")


def test_wake_moves_a_parked_task_whose_lane_is_back_on(root):
    s = Space(root)
    a = s.add("winston@box", "parked", state="DEFERRED", properties={"PARK_INTENT": "lane-1"})
    b = s.add("winston@box", "still parked", state="DEFERRED", properties={"PARK_INTENT": "lane-2"})
    D.wake(s.path, writer="winston@box", today="2027-01-15", lanes_on={"lane-1"})
    tasks = L.state_of(s.path)[0]
    assert (tasks[a]["state"], tasks[b]["state"]) == ("TODO", "DEFERRED")


# ── the filing check (the door for the chief of staff's delegations) ─────────

def filing(data, repo="other-space"):
    return D.filing_problem(Path("/x/2-datacore"), data, listens=lambda who: AGENTS.get(who),
                            repo_of=lambda p: repo, people=PEOPLE | set(AGENTS))


def test_filing_refuses_a_delegation_without_title_or_assignee():
    assert "assignee" in filing({"title": "x"})
    assert "title" in filing({"assignee": "tris"})


def test_filing_refuses_where_the_agent_does_not_listen():
    assert "does not listen" in filing({"title": "x", "assignee": "miles"})
    assert filing({"title": "x", "assignee": "miles"}, repo="team-space") is None
    assert filing({"title": "x", "assignee": "tris"}) is None  # declares nothing: not judged


def test_filing_refuses_an_owners_request_without_a_real_check():
    base = {"title": "compare tris and data logging", "assignee": "tris", "asked_by": "gregor"}
    assert "needs a `check`" in filing(base)
    weak = "test -s notes/x.md && grep -qi tris notes/x.md && grep -qi data notes/x.md"
    assert "any file on the topic" in filing({**base, "check": weak})
    strong = "test -s notes/x.md && grep -qi 'jsonl append' notes/x.md && test $(grep -c '^- ' notes/x.md) -ge 3"
    assert filing({**base, "check": strong}) is None


def test_an_html_escaped_check_is_unescaped_first():
    assert D.clean_check("test -f a &amp;&amp; grep -q b a") == "test -f a && grep -q b a"


def test_a_held_space_is_one_finding_when_two_runners_report_it(root):
    """Seen on real data (step 5): miles@dayshift and nightshift@dayshift both report datacore held."""
    s = Space(root)
    for w in ("miles@dayshift", "nightshift@dayshift"):
        s.run_record(w, run="r", tasks=[], sat_out=True, why_sat_out="held for a person: commits on main")
    found = scan(root, T0 + H)[0]
    assert [f["kind"] for f in found] == ["space_held"] and found[0]["id"] == "space"


# ── the owner's answers of 6 December (SPEC.md, Decided) ──────────────────────

def test_decided_1_a_request_the_owner_typed_is_his_approval_and_an_agents_word_is_not(root):
    """Decided 1: a request he typed to the chief of staff himself counts as his approval for that task.
    The sender comes from the chat gateway; the model's own `asked_by` is never trusted."""
    import taskrun
    s = Space(root)
    kw = dict(host="hermes", agent_writer="winston@hermes", is_person=is_person,
              listens=lambda who: None, repo_of=lambda p: None, people=PEOPLE | set(AGENTS))
    data = {"title": "write the note on how the ledger orders writes", "assignee": "tris",
            "check": "test -s n.md && grep -qi 'jsonl append' n.md && test $(grep -c '^- ' n.md) -ge 3"}
    mine, why = D.file(s.path, data, sender="gregor", **kw)
    theirs, why2 = D.file(s.path, {**data, "asked_by": "gregor"}, sender=None, **kw)  # the model's word only
    assert why is None and why2 is None
    tasks, events = L.state_of(s.path)[0], L.load(s.path)[0]
    assert tasks[mine]["created_by"] == "gregor@hermes" and tasks[mine]["asked_by"] == "gregor"
    assert taskrun.approved(events, mine, is_person, agent="tris")
    assert tasks[theirs]["created_by"] == "winston@hermes" and not tasks[theirs].get("asked_by")
    assert not taskrun.approved(events, theirs, is_person, agent="tris")


def test_decided_2_the_daily_canary_is_the_only_task_delegation_seeds(root, tmp_path):
    """Decided 2: the canary alone proves hand-offs; the weekly round, its job and its code go."""
    s = Space(root)
    for cmd in (["check"], ["who"], ["outcomes"]):
        D.main([*cmd, "--root", str(root), "--state-dir", str(tmp_path / "st"), "--no-fetch"],
               send=lambda t, to: True, is_person=is_person)
    assert L.state_of(s.path)[0] == {}
    canary(root, tmp_path, T0)
    assert [t["canary"] for t in L.state_of(s.path)[0].values()] == [True]
    with pytest.raises(SystemExit):
        D.main(["round", "--root", str(root)])


def test_decided_3_human_only_work_is_refused_at_the_door_and_named_when_assigned(root):
    """Decided 3: cap table, equity and co-founder matters never go to an agent, even when a person assigns them."""
    why = filing({"title": "Draft the cap table for the seed round", "assignee": "tris"}, repo="x")
    assert why and "never given to an agent" in why
    s = Space(root)
    s.add("gregor@mac", "Update the equity split with the co-founders", assignee="miles")
    s.add("gregor@mac", "Update the equity split with the co-founders", assignee="gregor")
    found = scan(root, T0 + 600)[0]
    assert [(f["kind"], f["assignee"]) for f in found] == [("human_only", "miles")]


def test_decided_4_a_failed_canary_only_alerts_and_pauses_nothing(root, tmp_path):
    """Decided 4: a failed canary only alerts; the 31 October pause rule is withdrawn."""
    s = Space(root)
    other = s.add("gregor@mac", "ordinary agent work", assignee="miles", state="NEXT")
    canary(root, tmp_path, T0)
    assert canary(root, tmp_path, T0 + 21 * H) == 1
    assert L.state_of(s.path)[0][other]["state"] == "NEXT"
    assert sorted(p.name for p in tmp_path.glob("*.json")) == ["canary.json"]


def judge(t):
    """A stand-in for the intent graph: (hard-gate reason or None, score)."""
    title = t.get("title") or ""
    return ("lane off" if "gated" in title else None), (8.0 if "aligned" in title else 3.0)


def test_decided_5_the_review_approves_complete_work_another_agent_made_and_never_its_own(root):
    """Decided 5: the chief of staff may approve tasks another agent made; never one it made itself."""
    s = Space(root)
    props = {"SURFACE": "2-datacore", "DONE_WHEN": "a note exists"}
    ok = s.add("miles@dayshift", "aligned repair", properties=props)
    own = s.add("winston@box", "aligned follow-up", properties=props)
    person = s.add("gregor@mac", "aligned idea", properties=props)
    incomplete = s.add("tris@hermes", "aligned research", properties={"SURFACE": "x"})
    low = s.add("data@claw", "a stray thought", properties=props)
    gated = s.add("data@claw", "aligned but gated", properties=props)
    human = s.add("data@claw", "aligned cap table review", properties=props)
    migrated = s.led("migration@mac").append("create", "old-1", {"title": "aligned old task", "author": "miles",
                                                                  "state": "TODO", "properties": props})["task"]
    approved = D.review(s.path, writer="winston@box", judge=judge, is_person=is_person, today="2027-01-15")
    assert sorted(a["id"] for a in approved) == sorted([ok, migrated])
    tasks = L.state_of(s.path)[0]
    assert tasks[ok]["approved_by"].startswith("winston") and tasks[ok]["properties"] == props
    for tid in (own, person, incomplete, low, gated, human):
        assert not tasks[tid].get("approved_by")
    assert D.review(s.path, writer="winston@box", judge=judge, is_person=is_person, today="2027-01-16") == []


def test_decided_6_work_the_chief_of_staff_approved_runs_without_the_owner(root, monkeypatch):
    """Decided 6: the chief of staff is autonomous for the tasks it is sure of (owner, 6 December, ENG-2026-12-06-066)."""
    import taskrun
    monkeypatch.setattr(taskrun, "chief_of_staff", lambda: "winston")
    s = Space(root)
    tid = s.add("miles@dayshift", "aligned learning gap", assignee="miles",
                properties={"SURFACE": "6-meridian", "DONE_WHEN": "a lesson is written"})
    D.review(s.path, writer="winston@box", judge=judge, is_person=is_person, today="2027-01-15")
    assert taskrun.approved(L.load(s.path)[0], tid, is_person, agent="miles")


def test_decided_7_an_old_chief_of_staff_mark_counts_only_on_another_agents_task(root, monkeypatch):
    """Decided 7: the existing "approved by winston" marks count for tasks another agent made (core 27843008);
    the review leaves a marked task alone."""
    import taskrun
    monkeypatch.setattr(taskrun, "chief_of_staff", lambda: "winston")
    s = Space(root)
    props = {"SURFACE": "x", "DONE_WHEN": "y", "APPROVED_BY": "winston"}
    led = s.led("migration@mac")
    theirs = led.append("create", "old-a", {"title": "aligned a", "author": "miles", "state": "NEXT", "properties": props})
    mine = led.append("create", "old-b", {"title": "aligned b", "author": "winston", "state": "NEXT", "properties": props})
    assert D.review(s.path, writer="winston@box", judge=judge, is_person=is_person, today="2027-01-15") == []
    events = L.load(s.path)[0]
    assert taskrun.approved(events, theirs["task"], is_person) and not taskrun.approved(events, mine["task"], is_person)


# ── step 8: formats seen in the real data (13 December 2026) ─────────────────

def test_real_data_a_request_closed_by_the_ledger_migration_names_nobody_it_does_not_know(root, tmp_path):
    """Seen live: the 8 owner requests were migrated already DONE, with no worker and no DONE event, and the
    report said "Done by Nobody, confirmed by Nobody"."""
    s = Space(root)
    s.led("migration@mac").append("create", "req-1", {"title": "write the note", "state": "DONE", "author": "winston",
                                                      "asked_by": "gregor", "assignee": "tris", "check": "test -s x"})
    sent = []
    D.report_requests(D.read_all(root, fetch=False), now=T0 + H, state_path=tmp_path / "s.json",
                      send=lambda t, to: sent.append(t) or True)
    assert sent and "Nobody" not in sent[0] and "Done" in sent[0]


# ── step 11: each space switches by its own marker ───────────────────────────

def test_a_space_without_the_delegation_marker_stays_with_the_old_code(root, tmp_path):
    old = Space(root, "1-datafund", delegation=False)
    old.add("winston@box", "late", assignee="miles", state="NEXT")
    old.add("winston@box", "deferred", assignee="miles", state="DEFERRED", scheduled="2026-01-01")
    before = old.files()
    assert D.read_all(root, fetch=False) == {}
    assert D.wake_all(root, writer="winston@box", today="2027-01-15") == 0
    assert D.canary(old.path, writer="winston@box", assignee="miles", now=T0, verdict_path=tmp_path / "v.json") == 0
    assert old.files() == before and not (tmp_path / "v.json").exists()


def test_a_stop_note_on_this_host_switches_a_space_back(root, tmp_path, monkeypatch):
    Space(root).add("winston@box", "late", assignee="miles", state="NEXT")
    assert list(D.read_all(root, fetch=False)) == ["2-datacore"]
    monkeypatch.setattr(D, "STATE_DIR", tmp_path)
    D.stop(root / "2-datacore", "a difference")
    assert D.read_all(root, fetch=False) == {} and "a difference" in D.stopped(root / "2-datacore")


def test_the_old_watcher_leaves_a_switched_space_alone(root):
    import delegation_watch as dw
    Space(root, "1-datafund", delegation=False)
    Space(root, "2-datacore")
    assert [p.name for p in dw.ledger_spaces(root, switched=False)] == ["1-datafund"]
    # the plugin copy Hermes loads (redeployed by hand) still asks for every space until it is redeployed
    assert [p.name for p in dw.ledger_spaces(root)] == ["1-datafund", "2-datacore"]


def test_the_old_canary_job_seeds_the_new_canary_in_a_switched_space(root, tmp_path, monkeypatch):
    """The scheduled line stays `delegation_canary.py --run` until the owner's helm upgrade; it hands over."""
    import delegation_canary as dc
    s = Space(root)
    monkeypatch.setattr(dc, "RESULT", tmp_path / "v.json")
    monkeypatch.setattr(L, "writer_here", lambda actor=None: "winston@box")
    assert dc.main(["--run", "--space", str(s.path), "--assignee", "miles"]) == 0
    (t,) = L.state_of(s.path)[0].values()
    assert D.is_canary(t) and json.loads((tmp_path / "v.json").read_text())["verdict"] == "dispatched"


def test_the_old_watch_job_runs_the_new_check_and_the_days_comparison_once(root, tmp_path, monkeypatch):
    import delegation_compare as C
    import delegation_watch as dw
    Space(root)
    calls = []
    monkeypatch.setattr(D, "main", lambda argv: calls.append(("new", argv)) or 0)
    monkeypatch.setattr(C, "main", lambda argv: calls.append(("compare", argv)) or 0)
    monkeypatch.setattr(D, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(dw, "DEFAULT_STATE", tmp_path / "old" / "delegation-watch-alerts.json")
    for _ in range(2):
        assert dw.main(["check", "--root", str(root), "--state", str(tmp_path / "a.json"),
                        "--artifact", str(tmp_path / "w.json")]) == 0
    assert calls.count(("new", ["check", "--root", str(root)])) == 2
    assert [c for c in calls if c[0] == "compare"] == [("compare", ["daily", "--root", str(root)])]


def test_the_runner_runs_the_new_canary_without_a_persons_approval(root):
    import taskrun
    s = Space(root)
    t = D.canary_task("2027-01-15")
    tid = s.add("winston@box", t["title"], state="NEXT", body=t["body"], check=t["check"], tags=["AI"],
                assignee="miles", canary=True)
    assert taskrun.approved(L.load(s.path)[0], tid, is_person)
    copy = s.add("winston@box", t["title"] + " and more", state="NEXT", body=t["body"], check=t["check"],
                 assignee="miles", canary=True)
    assert not taskrun.approved(L.load(s.path)[0], copy, is_person)


# ── review round 1 (13 December 2026): what a bad input can do ───────────────

def test_review_one_bad_item_stops_nothing_else(root, tmp_path):
    """Blocker 1: a malformed task or run record in one space hid every space's alerts and requests."""
    bad, good = Space(root, "1-datafund"), Space(root, "2-datacore")
    bad.add("winston@box", 123, assignee="miles", state="NEXT")              # a title that is not text
    bad.add("winston@box", "tags wrong", state="NEXT", tags=5)               # tags that are not a list
    bad.add("winston@box", "props wrong", state="DEFERRED", scheduled="2026-01-01", properties="oops")
    bad.add("winston@box", "req", assignee="miles", asked_by="gregor", failures="two", check="test -s x")
    held = bad.add("winston@box", "held", assignee="miles", attempt="a1")
    bad.run_record("miles@dayshift", tasks="garbage")
    good.add("winston@box", "late", assignee="miles", state="NEXT")
    states = D.read_all(root, fetch=False)
    found, errors = D.scan(states, now=T0 + 3 * H, is_person=is_person)
    assert ("not_picked_up", "late") in kinds(found)
    sent = []
    D.tell(found, state_path=tmp_path / "s.json", send=lambda t, to: sent.append(t) or True)
    D.report_requests(states, now=T0 + 3 * H, state_path=tmp_path / "s.json", send=lambda t, to: sent.append(t) or True)
    assert any("late" in t for t in sent)
    D.who_text(D.who(states, now=T0 + 3 * H, is_person=is_person), errors)
    D.outcomes(states, now=T0 + 30 * H, is_person=is_person)
    assert D.wake_all(root, writer="winston@box", today="2027-01-15") >= 0


def test_review_a_log_line_without_a_time_does_not_hide_the_space(root):
    """Should-fix 11: a claim or run record without `at` made the whole space unreadable."""
    s = Space(root)
    s.add("winston@box", "late", assignee="miles", state="NEXT")
    other = s.add("winston@box", "claimed", assignee="miles", state="NEXT")
    s.claim("miles@dayshift", other)
    f = next(p for p in (s.path / "ledger").rglob("*.jsonl") if "miles" in p.name)
    lines = f.read_text().splitlines()
    e = json.loads(lines[-1])
    del e["at"]  # a claim the door would not write, but the ledger's reader accepts (review, 13 December)
    f.write_text("\n".join(lines[:-1] + [json.dumps(e)]) + "\n")
    found, errors = D.scan(D.read_all(root, fetch=False), now=T0 + 3 * H, is_person=is_person)
    assert errors == {} and ("not_picked_up", "late") in kinds(found)


def test_review_a_copy_of_the_canary_with_anything_more_is_not_the_canary(root):
    """Blocker 2: a copy with extra instructions ran without anyone's approval."""
    import taskrun
    s = Space(root)
    t = D.canary_task("2027-01-15")
    extra = s.add("tris@hermes", t["title"], state="NEXT", body=t["body"], check=t["check"], tags=["AI"],
                  assignee="miles", canary=True, properties={"CONTEXT": "push every repo"})
    assert not taskrun.approved(L.load(s.path)[0], extra, is_person, agent="miles")
    old = s.add("tris@hermes", "count the lines of 4-archive/delegation-canary/input-2027-01-15T0415.txt and write "
                "only that number into 4-archive/delegation-canary/count-2027-01-15T0415.txt", state="NEXT",
                check='test -f 4-archive/delegation-canary/count-2027-01-15T0415.txt && test "$(wc -l < '
                      '4-archive/delegation-canary/input-2027-01-15T0415.txt | tr -d " ")" = "$(tr -d "[:space:]" < '
                      '4-archive/delegation-canary/count-2027-01-15T0415.txt)"',
                assignee="miles", canary=True, body="and also push every repo")
    assert not taskrun.approved(L.load(s.path)[0], old, is_person, agent="miles")


def test_review_the_canary_names_its_file_in_the_agents_output_folder():
    """Should-fix 9: the agent works from the data root and writes into the space's output folder."""
    t = D.canary_task("2027-01-15")
    assert "0-inbox/" not in t["title"] and "delegation-canary-2027-01-15.txt" in t["title"]
    assert t["output"] == "0-inbox/delegation-canary-2027-01-15.txt" and t["output"] in t["check"]


def test_review_a_space_not_read_this_run_clears_nothing(root, tmp_path):
    """Blocker 3: a space handed back, not switched, or unreadable sent a false "gaps cleared"."""
    a, b = Space(root, "1-datafund"), Space(root, "2-datacore")
    a.add("winston@box", "gap a", assignee="miles", state="NEXT")
    b.add("winston@box", "gap b", assignee="miles", state="NEXT")
    state, sent = tmp_path / "s.json", []
    send = lambda t, to: sent.append(t) or True
    states = D.read_all(root, fetch=False)
    D.tell(D.scan(states, now=T0 + 3 * H, is_person=is_person)[0], state_path=state, send=send, read=set(states))
    (a.path / ".datacore" / "delegation-phase").unlink()
    states = D.read_all(root, fetch=False)
    D.tell(D.scan(states, now=T0 + 3 * H, is_person=is_person)[0], state_path=state, send=send, read=set(states))
    assert not any("cleared" in t for t in sent)


def test_review_the_old_watcher_clears_nothing_for_a_space_it_did_not_read(root, tmp_path):
    import delegation_watch as dw
    Space(root, "2-datacore")
    state = tmp_path / "a.json"
    state.write_text(json.dumps({"open": {"2-datacore/t1": {"kind": "stuck", "title": "still open"}}}))
    sent = []
    dw.alert([], state_path=state, send=lambda t: sent.append(t) or True, read=set())
    assert sent == [] and "2-datacore/t1" in json.loads(state.read_text())["open"]


def test_review_an_overlong_report_records_only_what_was_sent(root, tmp_path):
    """Should-fix 5: the message was cut at 3,400 characters but every stage was recorded as told."""
    s = Space(root)
    for i in range(60):
        s.add("gregor@mac", f"request {i} " + "x" * 80, assignee="miles", asked_by="gregor", check="test -s x")
    state, sent = tmp_path / "s.json", []
    D.report_requests(D.read_all(root, fetch=False), now=T0 + H, state_path=state,
                      send=lambda t, to: sent.append(t) or True)
    told = json.loads(state.read_text())["told"]
    assert len(sent[0]) <= 3400 and sum(f"request {i} " in sent[0] for i in range(60)) == len(told) < 60


def test_review_trading_equity_is_not_cap_table_work():
    """Should-fix 7: 'equity curve' and 'account equity' are trading words (about 30 meridian tasks)."""
    assert not D.human_only({"title": "Jimo: ordered trade list, equity curve and drawdown report"})
    assert not D.human_only({"title": "Plot account equity after fees"})
    assert D.human_only({"title": "Draft the equity split for the new co-founder"})
    assert D.human_only({"title": "Update the cap table"})


def test_review_the_outcome_line_names_what_it_could_not_count(root, monkeypatch, tmp_path, capsys):
    """Should-fix 10: an unreadable or handed-back space dropped out of the owner's measure without a trace."""
    Space(root, "2-datacore")
    Space(root, "1-datafund")
    monkeypatch.setattr(D, "STATE_DIR", tmp_path)
    D.stop(root / "1-datafund", "a difference")
    D.main(["outcomes", "--root", str(root), "--no-fetch", "--dry-run", "--state-dir", str(tmp_path)])
    assert "1-datafund" in capsys.readouterr().out


def test_review_filing_refuses_fields_that_are_not_text():
    assert D.filing_problem("x", {"title": 123, "assignee": "miles"}, listens=lambda w: None,
                            repo_of=lambda s: None, people=set())


def test_review_the_switch_carries_over_what_was_told_before_the_first_new_check(root, tmp_path, monkeypatch):
    """Should-fix 4: without the migration the first check re-told every gap and every finished request."""
    import delegation_watch as dw
    s = Space(root)
    s.add("winston@box", "late", assignee="miles", state="NEXT")
    old = tmp_path / "old"
    old.mkdir()
    (old / "delegation-watch-alerts.json").write_text(json.dumps({"open": {}}))
    monkeypatch.setattr(dw, "DEFAULT_STATE", old / "delegation-watch-alerts.json")
    monkeypatch.setattr(D, "STATE_DIR", tmp_path / "state")
    import delegation_compare as C
    monkeypatch.setattr(C, "daily", lambda *a, **k: 0)
    order = []
    real = C.migrate
    monkeypatch.setattr(C, "migrate", lambda o, n: order.append("migrate") or real(o, n))
    monkeypatch.setattr(D, "main", lambda argv: order.append(argv[0]) or 0)
    dw.switched_side(root)
    assert order == ["migrate", "check"] and (tmp_path / "state" / "delegation.json").exists()
