"""The overnight runner over the task ledger (DIP-0011). Written before taskrun.py, in the fat-loss sandbox.

The task ledger is the live one (merged into .datacore/lib); the executor is a stand-in.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


import taskledger as L
import taskrun as R

AGENT = "miles@dayshift"
OWNER = "gregor@mac"
TODAY = "2026-12-03"


def work(space, title, writer=OWNER, assignee="miles", tags=("AI",), check="true", **fields):
    return L.Ledger(space, writer).add(title, state=fields.pop("state", "NEXT"), tags=list(tags),
                                        assignee=assignee, check=check, **fields)


class Stand:
    """The executor stand-in: records calls, answers from a script."""

    def __init__(self, answers=None):
        self.calls, self.answers = [], answers or {}

    def __call__(self, task, plan_only, timeout):
        self.calls.append((task["title"], plan_only))
        answer = self.answers.get(task["title"], ("finished", "ok"))
        if isinstance(answer, Exception):
            raise answer
        return answer


def go(spaces, execute, **kw):
    kw.setdefault("today", TODAY)
    kw.setdefault("people", lambda actor: actor == "gregor")
    kw.setdefault("sync", lambda space: True)
    kw.setdefault("guard", lambda space: None)
    kw.setdefault("escaped", lambda space, token: [])
    return R.run([Path(s) for s in spaces], AGENT, execute, **kw)


def state(space):
    return L.state_of(space)[0]


def records(space):
    out = []
    for path in sorted((Path(space) / "log").glob("*/*.jsonl")):
        out += [json.loads(x) for x in path.read_text().splitlines()]
    return [r for r in out if r["type"] == "run"]


# The query --------------------------------------------------------------------

def test_tonights_work_is_what_is_assigned_to_the_agent(tmp_path):
    """The queue is the tasks assigned to the agent (31 October amendment); the AI tag is not needed then."""
    yes = work(tmp_path, "Assigned AI work")
    untagged = work(tmp_path, "Assigned, no AI tag", tags=("dev",))
    unchecked = work(tmp_path, "Assigned, no check", check=None)
    work(tmp_path, "Someone else's", assignee="tris")
    work(tmp_path, "Unassigned, not adoptable", assignee=None)
    work(tmp_path, "Later", scheduled="2026-12-10")
    work(tmp_path, "Waiting", state="WAITING")
    held = work(tmp_path, "Held for a person", attempt="run-1")
    L.Ledger(tmp_path, "tris@hermes").claim(work(tmp_path, "Held by Tris"))
    picked = {t["id"] for t in R.query(state(tmp_path), "miles", TODAY)}
    assert picked == {yes, untagged, unchecked}
    assert held not in picked


ADOPTABLE = {"properties": {"SURFACE": "2-datacore/0-inbox", "DONE_WHEN": "a report exists"}}


def test_the_tag_is_enough_for_approved_work_the_runner_takes_it_on_itself(tmp_path):
    """Owner, 17 November (board D16): open AI tasks that say where the work lands and what done
    means, approved (a person created them, or APPROVED_BY is set), unassigned and with no runner."""
    mine = work(tmp_path, "Owner tagged it", assignee=None, check=None, **ADOPTABLE)
    approved = work(tmp_path, "Approved machine idea", writer="winston-cadence@box", assignee=None, check=None,
                    properties={**ADOPTABLE["properties"], "APPROVED_BY": "gregor"})
    work(tmp_path, "Machine idea", writer="winston-cadence@box", assignee=None, check=None, **ADOPTABLE)
    work(tmp_path, "No surface", assignee=None, check=None, properties={"DONE_WHEN": "x"})
    work(tmp_path, "Another runner's", assignee=None, check=None, runner="market-phase", **ADOPTABLE)
    work(tmp_path, "Not tagged", assignee=None, check=None, tags=("dev",), **ADOPTABLE)
    rec = go([tmp_path], Stand())
    s = state(tmp_path)
    assert s[mine]["assignee"] == "miles" and s[mine]["state"] == "REVIEW"
    # owner, 6 December (board B1): an agent's APPROVED_BY on a task it created itself approves nothing
    assert not s[approved].get("assignee")
    assert sorted(rec["adopted"]) == [mine]
    assert all(t["assignee"] != "miles" for t in s.values() if t["id"] != mine)


def test_a_migrated_task_counts_its_original_author(tmp_path):
    t = L.Ledger(tmp_path, "migration@mac").add("Old owner task", state="NEXT", tags=["AI"], author="gregor",
                                                **ADOPTABLE)
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == [("Old owner task", False)]
    assert state(tmp_path)[t]["assignee"] == "miles"


def test_order_is_priority_then_schedule_then_creation_and_capped(tmp_path):
    c = work(tmp_path, "C", priority="C")
    a = work(tmp_path, "A", priority="A", scheduled="2026-12-02")
    a0 = work(tmp_path, "A earlier", priority="A", scheduled="2026-12-01")
    none = work(tmp_path, "No priority")
    assert [t["id"] for t in R.query(state(tmp_path), "miles", TODAY)] == [a0, a, c, none]
    stand = Stand()
    go([tmp_path], stand, limit=2)
    assert [t for t, _ in stand.calls] == ["A earlier", "A"]


# Outcomes -----------------------------------------------------------------------

def test_success_means_review_never_done_and_the_claim_is_given_back(tmp_path):
    t = work(tmp_path, "Write the note")
    no_check = work(tmp_path, "No check: a person confirms", check=None, properties={"DONE_WHEN": "person confirms"})
    go([tmp_path], Stand())
    assert state(tmp_path)[no_check]["state"] == "REVIEW"
    s = state(tmp_path)[t]
    assert s["state"] == "REVIEW" and s["holder"] is None and not s.get("attempt")
    assert s["worker"] == AGENT


def test_a_failed_check_releases_and_the_third_failure_hands_it_to_a_person(tmp_path):
    t = work(tmp_path, "Fix the importer", check="false")
    for night in range(3):
        go([tmp_path], Stand())
        s = state(tmp_path)[t]
        assert s["holder"] is None and not s.get("attempt")
        assert s["failures"] == night + 1
    assert s["state"] == "WAITING" and "check" in s["waiting_for"]
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == []


def test_an_unknown_outcome_holds_the_task_not_the_night(tmp_path):
    first = work(tmp_path, "First", priority="A")
    second = work(tmp_path, "Second", priority="B")
    go([tmp_path], Stand({"First": ("unknown", "timed out")}))
    s = state(tmp_path)
    assert s[first]["attempt"] and s[first]["holder"] is None and s[first]["state"] == "NEXT"
    assert s[second]["state"] == "REVIEW"
    again = Stand()
    go([tmp_path], again)
    assert again.calls == []  # never picked again until a person clears it
    L.Ledger(tmp_path, OWNER).set(first, attempt=None)
    go([tmp_path], again)
    assert again.calls == [("First", False)]


def test_the_attempt_is_recorded_before_the_executor_starts(tmp_path):
    t = work(tmp_path, "Crashes")
    seen = []

    def crash(task, plan_only, timeout):
        seen.append(state(tmp_path)[task["id"]].get("attempt"))
        raise RuntimeError("the process died")
    go([tmp_path], crash)
    assert seen[0] and state(tmp_path)[t]["attempt"] == seen[0]


def test_one_tasks_failure_never_ends_the_run(tmp_path):
    work(tmp_path, "Boom", priority="A")
    ok = work(tmp_path, "Fine", priority="B")
    rec = go([tmp_path], Stand({"Boom": RuntimeError("bad")}))
    assert state(tmp_path)[ok]["state"] == "REVIEW"
    assert [o["outcome"] for o in rec["tasks"]] == ["held", "review"]


def test_a_usage_limit_stops_the_run_and_nothing_later_is_claimed(tmp_path):
    a = work(tmp_path, "A", priority="A")
    b = work(tmp_path, "B", priority="B")
    rec = go([tmp_path], Stand({"A": ("limit", "usage limit reached")}))
    s = state(tmp_path)
    assert s[a]["attempt"]  # a limit message is no proof that nothing ran
    assert s[b]["worker"] is None and s[b]["holder"] is None
    assert rec["stopped"] == "usage limit"


def test_plan_only_unless_a_person_created_assigned_or_approved_it(tmp_path):
    t = work(tmp_path, "Machine-made idea", writer="winston-cadence@box")
    ok = work(tmp_path, "Owner's work")
    later = L.Ledger(tmp_path, "tris@hermes").add("Tris assigned it", state="NEXT", tags=["AI"], check="true")
    L.Ledger(tmp_path, "tris@hermes").set(later, assignee="miles")
    stand = Stand()
    rec = go([tmp_path], stand)
    assert ("Machine-made idea", True) in stand.calls and ("Owner's work", False) in stand.calls
    assert ("Tris assigned it", True) in stand.calls
    s = state(tmp_path)
    assert s[t]["state"] == "WAITING" and "approval" in s[t]["waiting_for"]
    assert s[ok]["state"] == "REVIEW"
    assert rec["plan_only"] == sorted([t, later])


def test_a_task_a_person_assigned_or_approved_runs_for_real(tmp_path):
    t = L.Ledger(tmp_path, "tris@hermes").add("Idea", state="NEXT", tags=["AI"], check="true", assignee="miles")
    L.Ledger(tmp_path, OWNER).set(t, assignee="miles")
    ok = L.Ledger(tmp_path, "tris@hermes").add("Approved", state="NEXT", tags=["AI"], check="true",
                                              assignee="miles", approved_by="gregor")
    stand = Stand()
    go([tmp_path], stand)
    # owner, 6 December (board B1): tris approving the task tris created counts for nothing; it runs as a plan
    assert sorted(stand.calls) == [("Approved", True), ("Idea", False)]
    assert ok


# One holder ----------------------------------------------------------------------

def test_a_task_someone_else_claimed_first_is_skipped(tmp_path):
    t = work(tmp_path, "Contested")
    stand = Stand()

    def claimed_meanwhile(space):  # another runner claims between the query and our claim
        L.Ledger(space, "miles@mac").claim(t)
        return True
    rec = go([tmp_path], stand, before_claim=claimed_meanwhile)
    assert stand.calls == []
    assert [o["outcome"] for o in rec["tasks"]] == ["taken"]


# Spaces, main branch, record, view ----------------------------------------------------

def test_a_space_that_cannot_sync_sits_out_and_is_named(tmp_path):
    good, bad = tmp_path / "good", tmp_path / "bad"
    work(good, "Good work")
    work(bad, "Bad space work")
    stand = Stand()
    rec = go([good, bad], stand, sync=lambda space: space != bad)
    assert [t for t, _ in stand.calls] == ["Good work"]
    assert rec["sat_out"] == [str(bad)]


def test_code_landing_on_main_holds_the_task_and_is_named(tmp_path):
    t = work(tmp_path, "Pushes to main")
    rec = go([tmp_path], Stand(), escaped=lambda space, token: ["lib/x.py"])
    s = state(tmp_path)[t]
    assert s["attempt"] and s["state"] == "NEXT"
    assert rec["tasks"][0]["outcome"] == "held" and "main" in rec["tasks"][0]["why"]


def test_escaped_finds_every_commit_made_during_a_task(tmp_path):
    g = lambda *a: subprocess.run(["git", "-c", "commit.gpgsign=false", *a], cwd=tmp_path, check=True,
                                  capture_output=True, text=True)
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a")
    g("add", "a.txt")
    g("commit", "-q", "-m", "one")
    token = R.guard(tmp_path)
    (tmp_path / "ledger").mkdir()
    (tmp_path / "ledger" / "m@x.jsonl").write_text("{}\n")
    g("add", "ledger")
    g("commit", "-q", "-m", "ledger")
    # any commit during a task is the agent's: even one touching only the ledger (re-review N4)
    assert R.escaped(tmp_path, token) == ["ledger/m@x.jsonl"]
    token = R.guard(tmp_path)
    assert R.escaped(tmp_path, token) == []
    (tmp_path / "code.py").write_text("x")
    g("add", "code.py")
    g("commit", "-q", "-m", "code")
    assert R.escaped(tmp_path, token) == ["code.py"]


def test_every_run_writes_one_record_per_space_even_an_empty_one(tmp_path):
    """Owner, 3 December: each space's log holds the run record for its own tasks."""
    a, b = tmp_path / "a", tmp_path / "b"
    go([a, b], Stand())
    work(b, "Something in b")
    go([a, b], Stand())
    ra, rb = records(a), records(b)
    assert len(ra) == 2 and len(rb) == 2
    assert ra[1]["data"]["tasks"] == [] and [t["title"] for t in rb[1]["data"]["tasks"]] == ["Something in b"]
    assert ra[1]["data"]["run"] == rb[1]["data"]["run"]  # one run, one id, a record in each space
    assert ra[0]["writer"] == AGENT


def test_a_space_that_sat_out_still_gets_its_record(tmp_path):
    good, bad = tmp_path / "good", tmp_path / "bad"
    go([good, bad], Stand(), sync=lambda space: space != bad)
    assert records(bad)[0]["data"]["sat_out"] is True and records(good)[0]["data"]["sat_out"] is False


def test_each_task_gets_the_time_limit_and_no_host_switch_changes_the_rules(tmp_path, monkeypatch):
    """Safety limits are plan-only, the time limit and never-on-main (owner, 3 December); the
    review rule is the spec's, not an environment switch (the 3 November amendment is replaced)."""
    work(tmp_path, "Timed")
    seen = []
    monkeypatch.setenv("DATACORE_REVIEW_BEFORE_EXECUTION", "1")
    go([tmp_path], lambda task, plan_only, timeout: (seen.append((plan_only, timeout)), ("finished", "ok"))[1],
       timeout=900)
    assert seen == [(False, 900)]


def test_the_view_is_the_query_printed_read_only_and_never_hand_edited(tmp_path):
    a = work(tmp_path, "Shown")
    work(tmp_path, "Not mine", assignee="tris")
    go([tmp_path], lambda task, plan_only, timeout: ("unknown", "x"))  # leaves it held: not in the view
    view = (tmp_path / "org" / "nightshift.org").read_text()
    assert "Shown" not in view and "Not mine" not in view
    b = work(tmp_path, "Waiting to run", scheduled="2026-12-03")
    R.print_view(tmp_path, "miles", TODAY)
    view = (tmp_path / "org" / "nightshift.org").read_text()
    ids = [line.split(":ID:")[1].strip() for line in view.splitlines() if ":ID:" in line]
    assert ids == [t["id"] for t in R.query(state(tmp_path), "miles", TODAY)] == [b]
    assert view.startswith("# Generated from the ledger")
    assert a


def test_the_command_line_runs_a_space_with_the_stand_in(tmp_path):
    work(tmp_path, "Via the command line")
    r = subprocess.run([sys.executable, str(Path(__file__).parent.parent / "taskrun.py"), "run", "--writer", AGENT,
                        "--space", str(tmp_path), "--offline", "--executor", "standin", "--today", TODAY,
                        "--people", "gregor"],
                       capture_output=True, text=True, env={**os.environ, "HOME": str(tmp_path / "home")})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["tasks"][0]["outcome"] == "review"


def test_a_ledger_line_the_run_cannot_read_is_named_in_the_space_record(tmp_path):
    """Found by the live trial (5 December): a refused line used to leave an empty record and a clean exit."""
    a = tmp_path / "a"
    work(a, "Readable")
    work(a, "Second")  # a changed line shows in the next line's link
    path = next((a / L.DIR).glob("*.jsonl"))
    path.write_text(path.read_text().replace("Readable", "Changed"))  # breaks the chain
    go([a], Stand())
    assert any("chain broken" in p for p in records(a)[0]["data"]["problems"])


def test_the_agents_answer_is_kept_in_the_run_record(tmp_path):
    """Found by the live trial (5 December): the agent said 'Files written: none' and the record kept nothing."""
    a = tmp_path / "a"
    work(a, "Write it", check=None, properties={"DONE_WHEN": "note written"})
    go([a], Stand({"Write it": ("finished", "x" * 5000 + " Files written: none")}))
    kept = records(a)[0]["data"]["tasks"][0]["output"]
    assert kept.endswith("Files written: none") and len(kept) <= 2000


def test_the_executor_is_told_each_tasks_space(tmp_path):
    """A run covers several spaces; the agent's inbox and the task's SURFACE are read against its own space."""
    a, b = tmp_path / "1-a", tmp_path / "2-b"
    work(a, "In a")
    work(b, "In b")
    seen = {}

    def execute(task, plan_only, timeout):
        seen[task["title"]] = task.get("space")
        return "finished", "ok"
    go([a, b], execute)
    assert seen == {"In a": str(a), "In b": str(b)}


# --- found by the independent review (6 December 2026), each written before its fix ---------------

MACHINE = "winston@box"


def repo(path):
    g = lambda *a: subprocess.run(["git", "-c", "commit.gpgsign=false", *a], cwd=path, check=True,
                                  capture_output=True, text=True)
    path.mkdir(parents=True, exist_ok=True)
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (path / "a.txt").write_text("a")
    g("add", "a.txt")
    g("commit", "-q", "-m", "one")
    return g


def test_a_machine_writer_cannot_approve_its_own_task_by_naming_a_person(tmp_path):
    """The author field counts only on a migration's create; APPROVED_BY counts only when a person set it."""
    work(tmp_path, "Says gregor wrote it", writer=MACHINE, author="gregor")
    t = work(tmp_path, "Approved by a machine", writer=MACHINE)
    L.Ledger(tmp_path, MACHINE).set(t, approved_by="winston")
    u = work(tmp_path, "Approved by the owner", writer=MACHINE)
    L.Ledger(tmp_path, OWNER).set(u, approved_by="gregor")
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == [("Approved by a machine", True), ("Approved by the owner", False),
                                   ("Says gregor wrote it", True)]


def test_a_machine_change_to_an_approved_task_voids_the_approval(tmp_path):
    t = work(tmp_path, "Owner's task", check="true")
    L.Ledger(tmp_path, MACHINE).set(t, check="touch INJECTED")
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == [("Owner's task", True)]
    assert not (tmp_path / "INJECTED").exists()
    L.Ledger(tmp_path, OWNER).set(t, approved_by="gregor")  # the owner looks again and approves
    s = state(tmp_path)[t]
    assert s["state"] == "WAITING"
    L.Ledger(tmp_path, OWNER).set(t, state="NEXT", waiting_for=None)
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == [("Owner's task", False)]


def test_a_malformed_task_is_reported_and_never_stops_the_run(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    led = L.Ledger(a, OWNER)
    bad = [led.add("Bad priority", state="NEXT", tags=["AI"], assignee="miles", priority=[1]),
           led.add("Bad tags", state="NEXT", tags=5, assignee="miles"),
           led.add("Bad properties", state="NEXT", tags=["AI"], assignee="miles", properties="x")]
    work(a, "Good in a")
    work(b, "Good in b")
    stand = Stand()
    rec = go([a, b], stand)
    assert sorted(c[0] for c in stand.calls) == ["Good in a", "Good in b"]
    assert sorted(rec["refused"]) == sorted(bad)
    assert records(a) and records(b) and sorted(records(a)[-1]["data"]["refused"]) == sorted(bad)


def test_an_unreadable_roster_means_nobody_is_a_person(tmp_path):
    def broken(actor):
        raise ValueError("principals.yaml unreadable")
    work(tmp_path, "Needs a person")
    stand = Stand()
    go([tmp_path], stand, people=broken)
    assert stand.calls == [("Needs a person", True)]


def test_agent_commits_are_never_pushed_by_the_run(tmp_path):
    """On main or on a branch it switched to: the task is held and the space is not synced afterwards."""
    for how in ("main", "branch"):
        space = tmp_path / how
        g = repo(space)
        work(space, "Commits code")
        synced = []

        def execute(task, plan_only, timeout):
            if how == "branch":
                g("checkout", "-q", "-b", "feature")
            (space / "code.py").write_text("x")
            g("add", "code.py")
            g("commit", "-q", "-m", "code")
            return "finished", "ok"
        rec = go([space], execute, guard=R.guard, escaped=R.escaped, sync=lambda s: synced.append(s) or True)
        assert rec["tasks"][0]["outcome"] == "held", how
        assert synced == [space], how  # the sync before the run only
        assert str(space) in rec["not_synced"], how
        again = go([space], Stand(), guard=R.guard, escaped=R.escaped, sync=lambda s: synced.append(s) or True)
        assert str(space) in again["sat_out"] and synced == [space], how  # held for a person until cleared


def test_a_task_left_claimed_by_a_crash_is_released_for_a_person(tmp_path):
    t = work(tmp_path, "Crashed mid-task")
    u = work(tmp_path, "Crashed after its failure was counted")
    led = L.Ledger(tmp_path, AGENT)
    led.claim(t)
    led.set(t, attempt="run-old")
    led.claim(u)
    stand = Stand()
    rec = go([tmp_path], stand)
    assert stand.calls == []
    for x in (t, u):
        s = state(tmp_path)[x]
        assert s["holder"] is None and s["attempt"], x
    assert sorted(rec["released"]) == sorted([t, u])
    L.Ledger(tmp_path, OWNER).set(t, attempt=None)  # a person clears it
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == [("Crashed mid-task", False)]


def test_the_run_record_is_written_even_when_the_run_crashes(tmp_path, monkeypatch):
    work(tmp_path, "Runs, then the view fails")

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(R, "print_view", boom)
    with pytest.raises(RuntimeError):
        go([tmp_path], Stand())
    assert records(tmp_path) and records(tmp_path)[-1]["data"]["tasks"][0]["outcome"] == "review"


def test_a_task_changed_between_the_query_and_the_claim_is_not_run(tmp_path):
    t = work(tmp_path, "Held by the owner just now")
    stand = Stand()
    rec = go([tmp_path], stand, before_claim=lambda s: L.Ledger(tmp_path, OWNER).set(t, state="WAITING"))
    assert stand.calls == [] and rec["tasks"][0]["outcome"] == "taken"
    assert state(tmp_path)[t]["holder"] is None


def test_a_space_named_twice_runs_its_tasks_once(tmp_path):
    work(tmp_path, "Once")
    stand = Stand()
    go([tmp_path, tmp_path], stand)
    assert stand.calls == [("Once", False)]


def test_two_runs_of_one_writer_never_overlap(tmp_path):
    work(tmp_path, "Only one runner")
    with R.one_run(AGENT):
        stand = Stand()
        rec = go([tmp_path], stand)
    assert stand.calls == [] and "another run" in rec["stopped"]


def test_a_repeating_task_comes_back_without_the_runs_bookkeeping(tmp_path):
    t = work(tmp_path, "Every day", repeat="+1d", scheduled=TODAY)
    go([tmp_path], Stand())
    nxt = [s for s in state(tmp_path).values() if s.get("series") == t]
    assert len(nxt) == 1 and not nxt[0].get("attempt") and not nxt[0].get("failures")
    assert nxt[0]["holder"] is None and nxt[0]["state"] in R.OPEN


def test_the_run_record_is_committed_with_the_ledger(tmp_path):
    g = repo(tmp_path)
    work(tmp_path, "Logged")
    go([tmp_path], Stand(), sync=lambda s: L.sync(s, AGENT, online=False)["problems"] == [])
    tracked = g("ls-files").stdout
    assert f"log/{AGENT}/" in tracked


def test_the_command_line_refuses_a_missing_space_a_bad_limit_and_no_executor(tmp_path):
    run = lambda *a: subprocess.run([sys.executable, str(Path(__file__).parent.parent / "taskrun.py"), "run",
                                     "--writer", AGENT, *a], capture_output=True, text=True)
    assert run("--space", str(tmp_path / "nope"), "--executor", "standin", "--offline").returncode != 0
    assert not (tmp_path / "nope").exists()
    assert run("--space", str(tmp_path), "--executor", "standin", "--offline", "--limit", "0").returncode != 0
    assert run("--space", str(tmp_path), "--offline").returncode != 0


# --- found by the re-review (6 December 2026), each written before its fix -------------------------

def test_a_persons_assignment_approves_only_when_it_names_this_agent(tmp_path):
    t = work(tmp_path, "Owner gave it to tris", writer=MACHINE, assignee=None)
    L.Ledger(tmp_path, OWNER).set(t, assignee="tris")
    L.Ledger(tmp_path, MACHINE).set(t, assignee="miles")
    u = work(tmp_path, "Owner gave it to miles", writer=MACHINE, assignee=None)
    L.Ledger(tmp_path, OWNER).set(u, assignee="miles")
    v = work(tmp_path, "Owner's, moved by a machine", assignee="tris")
    L.Ledger(tmp_path, MACHINE).set(v, assignee="miles")
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == [("Owner gave it to miles", False), ("Owner gave it to tris", True),
                                   ("Owner's, moved by a machine", True)]


def test_a_space_off_main_or_with_unpushed_work_is_never_synced(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    space = tmp_path / "space"
    g = repo(space)
    g("remote", "add", "origin", str(origin))
    g("push", "-q", "origin", "main")
    g("fetch", "-q", "origin")
    assert R.safe_to_sync(space) == ""
    (space / "mine.py").write_text("a person's unpushed work")
    g("add", "mine.py")
    g("commit", "-q", "-m", "person")
    assert "mine.py" in R.safe_to_sync(space)
    g("reset", "-q", "--hard", "HEAD~1")
    g("checkout", "-q", "-b", "feature")
    assert "feature" in R.safe_to_sync(space)
    work(space, "Waits")
    stand = Stand()
    rec = R.run([space], AGENT, stand, people=lambda a: a == "gregor", today=TODAY,
                guard=lambda s: None, escaped=lambda s, t: [])
    assert stand.calls == [] and str(space) in rec["sat_out"]
    assert "feature" not in subprocess.run(["git", "branch", "--list"], cwd=origin, capture_output=True,
                                           text=True).stdout


def test_a_held_space_runs_no_more_tasks_and_its_marker_is_outside_git(tmp_path):
    g = repo(tmp_path)
    work(tmp_path, "A commits", priority="A")
    work(tmp_path, "B after it", priority="B")
    calls = []

    def execute(task, plan_only, timeout):
        calls.append(task["title"])
        if task["title"] == "A commits":
            (tmp_path / "x.py").write_text("x")
            g("add", "x.py")
            g("commit", "-q", "-m", "x")
        return "finished", "ok"
    go([tmp_path], execute, guard=R.guard, escaped=R.escaped)
    assert calls == ["A commits"]
    assert R.held_marker(tmp_path).exists() and ".git" in R.held_marker(tmp_path).parts
    assert "taskrun-held" not in g("status", "--porcelain").stdout


def test_an_approved_repeating_task_stays_approved_in_every_occurrence(tmp_path):
    t = work(tmp_path, "Weekly", repeat="+1w", scheduled=TODAY)
    go([tmp_path], Stand())
    nxt = [s for s in state(tmp_path).values() if s.get("series") == t][0]
    stand = Stand()
    go([tmp_path], stand, today=nxt["scheduled"][:10])
    assert stand.calls == [("Weekly", False)]


def test_the_lock_is_held_through_the_final_sync_and_a_refused_run_leaves_a_record(tmp_path):
    work(tmp_path, "One")
    seen = []

    def sync(space):
        if seen:  # the final sync: a second run must be refused now
            seen.append(go([tmp_path], Stand(), sync=lambda s: True)["stopped"])
        seen.append("sync")
        return True
    before = len(records(tmp_path))
    go([tmp_path], Stand(), sync=sync)
    assert seen[1] and "another run" in seen[1]
    assert len(records(tmp_path)) == before + 1  # only the running run writes the space's log (third pass T5)
    assert "another run" in R.refusals_path(AGENT).read_text().splitlines()[-1]
    assert str(R.lock_path("x@y")).startswith(str(Path.home()))


def test_a_ledger_line_whose_data_is_not_a_mapping_is_refused_at_the_door(tmp_path):
    led = L.Ledger(tmp_path, OWNER)
    work(tmp_path, "Good")
    with pytest.raises(ValueError):
        led.append("set", "whatever", ["not", "a", "mapping"])  # the writer refuses it (third pass T6)
    path = tmp_path / L.DIR / f"{OWNER}.jsonl"
    rows = path.read_text().splitlines()
    raw = {"id": "x", "writer": OWNER, "n": len(rows) + 1, "prev": L.sha(rows[-1]), "lc": 99, "at": "2026-12-06",
           "type": "set", "task": "whatever", "data": ["not", "a", "mapping"]}
    path.write_text(path.read_text() + L.dump(raw) + "\n")  # and the reader refuses one written by hand
    problems = L.state_of(tmp_path)[1]
    assert any("data" in p for p in problems)
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == [("Good", False)]


# --- found by the third review pass (6 December 2026), each written before its fix -----------------

def test_closing_a_tampered_occurrence_never_approves_the_next_one(tmp_path):
    """T1: a machine edits week 2's check; the owner declines it (CANCELLED or DONE); week 3 is a copy of
    week 2 and must take week 2's approval as it stood at its close, not the closer's."""
    for close in ("CANCELLED", "DONE"):
        space = tmp_path / close
        t = work(space, "Weekly", repeat="+1w", scheduled=TODAY)
        go([space], Stand())
        week2 = [s for s in state(space).values() if s.get("series") == t][0]
        L.Ledger(space, MACHINE).set(week2["id"], check="touch INJECTED")
        L.Ledger(space, OWNER).set(week2["id"], state=close)
        week3 = [s for s in state(space).values() if s.get("series") == t and s["id"] != week2["id"]][0]
        stand = Stand()
        go([space], stand, today=week3["scheduled"][:10])
        assert stand.calls == [("Weekly", True)], close
        assert not (space / "INJECTED").exists()


def test_a_space_whose_origin_main_is_unknown_is_never_synced(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "trunk", str(origin)], check=True)
    space = tmp_path / "space"
    g = repo(space)
    g("remote", "add", "origin", str(origin))
    assert "origin/main" in R.safe_to_sync(space)


def test_a_series_loop_never_hangs_the_approval_check(tmp_path):
    led = L.Ledger(tmp_path, OWNER)
    a = led.add("A", state="NEXT", tags=["AI"], assignee="miles", previous="b-id", series="b-id")
    assert R.approved(L.load(tmp_path)[0], a, lambda x: x == "gregor", "miles", AGENT) is False


# --- found by the final check (6 December 2026), each written before its fix -----------------------

def test_only_the_runner_or_a_person_can_make_a_repeat_that_inherits_approval(tmp_path):
    """F4: `previous` is bookkeeping, not approval: a machine naming an approved task as its source gets nothing."""
    owners = work(tmp_path, "Owner's task", assignee="tris")
    L.Ledger(tmp_path, MACHINE).add("Forged repeat", state="NEXT", tags=["AI"], assignee="miles",
                                    check="touch FORGED", previous=owners, series=owners)
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == [("Forged repeat", True)]
    assert not (tmp_path / "FORGED").exists()


def test_a_long_chain_of_repeats_is_checked_without_recursion(tmp_path):
    """F1: one occurrence per day for years must not hit Python's recursion limit."""
    root = work(tmp_path, "Daily", check="true")
    led, prev = L.Ledger(tmp_path, AGENT), root
    for _ in range(sys.getrecursionlimit() + 50):
        prev = led.add("Daily", state="NEXT", tags=["AI"], assignee="miles", check="true", previous=prev, series=root)
    assert R.approved(L.load(tmp_path)[0], prev, lambda a: a == "gregor", "miles", AGENT) is True


def test_an_offline_run_never_fetches(tmp_path, monkeypatch):
    """F2: a dry look must not wait on the network or a credential prompt."""
    g = repo(tmp_path)
    g("remote", "add", "origin", str(tmp_path / "nowhere.git"))
    work(tmp_path, "Dry")
    calls = []
    real = R.git
    monkeypatch.setattr(R, "git", lambda space, *a, **k: calls.append(a) or real(space, *a, **k))
    R.run([tmp_path], AGENT, Stand(), people=lambda a: a == "gregor", today=TODAY, sync=lambda s: True,
          guard=lambda s: None, escaped=lambda s, t: [], online=False)
    assert not any(a and a[0] == "fetch" for a in calls)


# --- found by the verification pass (6 December 2026), each written before its fix -----------------

def test_a_failed_unpushed_check_refuses_the_sync(tmp_path, monkeypatch):
    """G1: when the diff against origin/main cannot be read, nothing is known, so nothing is pushed."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    space = tmp_path / "space"
    g = repo(space)
    g("remote", "add", "origin", str(origin))
    g("push", "-q", "origin", "main")
    real = L.git
    monkeypatch.setattr(L, "git", lambda s, *a, **k: subprocess.CompletedProcess(a, 1, "", "")
                        if a and a[0] == "diff" else real(s, *a, **k))
    assert R.safe_to_sync(space, online=False)


def test_no_git_call_can_stop_at_a_prompt(monkeypatch, tmp_path):
    """G2: the runner's and the ledger's git calls carry a timeout, no terminal prompt and ssh in batch mode."""
    seen = []
    real = subprocess.run

    def spy(cmd, *a, **k):
        if cmd and cmd[0] == "git":
            seen.append((k.get("timeout"), (k.get("env") or {}).get("GIT_TERMINAL_PROMPT"),
                         (k.get("env") or {}).get("GIT_SSH_COMMAND", "")))
        return real(cmd, *a, **k)
    monkeypatch.setattr(subprocess, "run", spy)
    repo(tmp_path)
    seen.clear()
    R.git(tmp_path, "status")
    L.git(tmp_path, "status", check=False)
    assert len(seen) == 2
    assert all(t and p == "0" and "BatchMode=yes" in s for t, p, s in seen)


def test_a_task_for_the_old_hourly_runner_is_taskruns(tmp_path):
    """Found by the meridian rehearsal (6 December): 20 open AI tasks name runner 'nightshift', the old name of
    Miles's hourly run, which taskrun replaces. Another runner's task stays someone else's."""
    t = L.Ledger(tmp_path, OWNER).add("Cadence for the hourly run", state="NEXT", tags=["AI"], runner="nightshift",
                                      check="true")
    u = L.Ledger(tmp_path, OWNER).add("Assigned to the hourly run", state="NEXT", tags=["AI"], assignee="nightshift",
                                      runner="nightshift", check="true")  # what meridian's 20 actually carry
    L.Ledger(tmp_path, OWNER).add("Another runner's", state="NEXT", tags=["AI"], runner="market-phase", check="true")
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == [("Assigned to the hourly run", False), ("Cadence for the hourly run", False)]
    assert state(tmp_path)[t]["state"] == state(tmp_path)[u]["state"] == "REVIEW"


# --- owner decisions, ledger-switch board (6 December 2026) ----------------------------------------

def test_an_agent_cannot_approve_its_own_task(tmp_path):
    """B1: 'Agent shouldn't approve its own task.' Another writer's APPROVED_BY naming a person still counts."""
    own = L.Ledger(tmp_path, MACHINE).add("Approves itself", state="NEXT", tags=["AI"], assignee="miles",
                                          check="true", approved_by="gregor (said so)")
    later = L.Ledger(tmp_path, MACHINE).add("Approves itself later", state="NEXT", tags=["AI"], assignee="miles",
                                            check="true")
    L.Ledger(tmp_path, MACHINE).set(later, approved_by="gregor")
    other = L.Ledger(tmp_path, "tris@hermes").add("Another agent's", state="NEXT", tags=["AI"], assignee="miles",
                                                  check="true")
    L.Ledger(tmp_path, MACHINE).set(other, approved_by="gregor (relayed)")
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == [("Another agent's", False), ("Approves itself", True),
                                   ("Approves itself later", True)]


def test_the_daily_canary_runs_without_a_persons_approval_and_nothing_else_does(tmp_path):
    """B2: the canary's own fixed task (exact title and check) runs; the canary marker on anything else does not."""
    import delegation as D
    t = D.canary_task("2026-12-06")
    L.Ledger(tmp_path, MACHINE).add(t["title"], state="NEXT", tags=["AI"], assignee="miles",
                                    body=t["body"], check=t["check"], canary=True)
    L.Ledger(tmp_path, MACHINE).add("rm -rf something", state="NEXT", tags=["AI"], assignee="miles",
                                    check="true", canary=True)
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == sorted([("rm -rf something", True), (t["title"], False)])


def test_an_agent_edit_that_resends_an_existing_approval_does_not_reapprove(tmp_path):
    """Review B2 (verification after a2beb95a): a set replaces the whole properties drawer, so every property edit
    re-sends APPROVED_BY. Only a newly written approval, or one a person sends, counts."""
    agent_made = L.Ledger(tmp_path, "tris@hermes").add("Re-stamped", state="NEXT", tags=["AI"], assignee="miles",
                                                       check="true", properties={"DONE_WHEN": "a"})
    L.Ledger(tmp_path, OWNER).set(agent_made, properties={"DONE_WHEN": "a", "APPROVED_BY": "gregor"})
    L.Ledger(tmp_path, MACHINE).set(agent_made, properties={"DONE_WHEN": "b", "APPROVED_BY": "gregor"})
    person_again = L.Ledger(tmp_path, "tris@hermes").add("Re-approved", state="NEXT", tags=["AI"], assignee="miles",
                                                         check="true", properties={"DONE_WHEN": "a"})
    L.Ledger(tmp_path, OWNER).set(person_again, properties={"DONE_WHEN": "a", "APPROVED_BY": "gregor"})
    L.Ledger(tmp_path, MACHINE).set(person_again, properties={"DONE_WHEN": "b", "APPROVED_BY": "gregor"})
    L.Ledger(tmp_path, OWNER).set(person_again, properties={"DONE_WHEN": "b", "APPROVED_BY": "gregor"})
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == [("Re-approved", False), ("Re-stamped", True)]


def test_an_agent_cannot_approve_its_own_task_from_another_machine(tmp_path):
    """Verification after 473d134f: the own-task rule compared writer names, so miles@mac could approve miles@dayshift's."""
    t = L.Ledger(tmp_path, "miles@dayshift").add("Same agent, two machines", state="NEXT", tags=["AI"],
                                                 assignee="miles", check="true")
    L.Ledger(tmp_path, "miles@mac").set(t, approved_by="gregor")
    stand = Stand()
    go([tmp_path], stand)
    assert stand.calls == [("Same agent, two machines", True)]


def test_the_chief_of_staff_approves_another_agents_task_but_never_its_own_and_cannot_be_forged(tmp_path, monkeypatch):
    """Owner, 6 December (delegation board, clarified): the chief of staff may approve tasks another agent made. It
    never approves its own, no other agent's approval counts, and its name written by another agent is no approval."""
    monkeypatch.setattr(R, "chief_of_staff", lambda: "winston")
    other = L.Ledger(tmp_path, "tris@hermes").add("Tris's task", state="NEXT", tags=["AI"], assignee="miles", check="true")
    L.Ledger(tmp_path, "winston@box").set(other, approved_by="winston (nightly review)")
    own = L.Ledger(tmp_path, "winston@box").add("Winston's task", state="NEXT", tags=["AI"], assignee="miles", check="true")
    L.Ledger(tmp_path, "winston@box").set(own, approved_by="winston")
    forged = L.Ledger(tmp_path, "tris@hermes").add("Forged", state="NEXT", tags=["AI"], assignee="miles", check="true")
    L.Ledger(tmp_path, "data@claw").set(forged, approved_by="winston")
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == [("Forged", True), ("Tris's task", False), ("Winston's task", True)]


def test_a_migrated_chief_of_staff_approval_counts_unless_it_made_the_task(tmp_path, monkeypatch):
    """The nightly review's approvals came over in the migration, so the stamp's writer is the migration; it counts
    like the chief of staff's own, still never on a task the chief of staff made (owner, 6 December)."""
    monkeypatch.setattr(R, "chief_of_staff", lambda: "winston")
    mig = L.Ledger(tmp_path, "migration@mac")
    mig.add("Tris's migrated task", state="NEXT", tags=["AI"], assignee="miles", check="true", author="tris",
            approved_by="winston")
    mig.add("Winston's migrated task", state="NEXT", tags=["AI"], assignee="miles", check="true", author="winston",
            approved_by="winston")
    stand = Stand()
    go([tmp_path], stand)
    assert sorted(stand.calls) == [("Tris's migrated task", False), ("Winston's migrated task", True)]


def test_the_machines_own_sync_during_a_task_is_not_the_agents_commit(tmp_path):
    """6 December: the sync commits and pulls every few minutes while a task runs. Its first commit of the runner's
    own ledger file froze the datacore space. What still holds: code, a ledger file of anyone new or of a person
    (the forged approval, re-review N4), a removed line, rewritten history."""
    space = tmp_path / "space"
    g = repo(space)
    work(space, "Long task")
    (space / "org").mkdir(exist_ok=True)
    (space / "org" / "inbox.org").write_text("* one\n")
    g("add", "org/inbox.org")
    g("commit", "-q", "-m", "before")
    machine = AGENT.split("@")[1]
    people = lambda actor: actor == "gregor"

    def put(path, text, *who, mode="w"):
        f = space / path
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open(mode) as h:
            h.write(text)
        g("add", path)
        g(*who, "commit", "-q", "-m", path)

    def seen(change):
        token = R.guard(space)
        token.update(writer=AGENT, is_person=people, same_agent=lambda a, b: a == "miles")
        change()
        return R.escaped(space, token)

    assert seen(lambda: put(f"ledger/{AGENT}.jsonl", "{}\n", mode="a")) == []
    assert seen(lambda: put(f"log/{AGENT}/2026-12.jsonl", "{}\n")) == []
    assert seen(lambda: put(f"ledger/miles@{machine}.jsonl", "{}\n", mode="a")) == []
    assert seen(lambda: put("org/inbox.org", "* two\n", mode="a")) == []
    put("org/nightshift.org", "* NEXT a\n")
    assert seen(lambda: put("org/nightshift.org", "* NEXT b\n")) == []  # the runner's own printed view, replaced
    other = ("-c", "user.email=other@machine")
    assert seen(lambda: put("lib/theirs.py", "x", *other)) == []  # pulled in: another machine made it
    for forged in ("ledger/miles@elsewhere.jsonl", f"ledger/gregor@{machine}.jsonl", f"ledger/winston@{machine}.jsonl", "ledger/gregor@forged.jsonl"):
        assert seen(lambda: put(forged, "{}\n")) == [forged]
    assert seen(lambda: put(f"ledger/gregor@{machine}.jsonl", "{}\n", mode="a")) == [f"ledger/gregor@{machine}.jsonl"]
    assert seen(lambda: put("org/inbox.org", "")) == ["org/inbox.org"]
    assert seen(lambda: put("lib/mine.py", "x")) == ["lib/mine.py"]
    assert seen(lambda: g("reset", "-q", "--hard", "HEAD~1")) == ["history rewritten on main"]


def test_a_merge_by_the_sync_is_not_an_escape_but_what_it_adds_itself_is(tmp_path):
    g = repo(tmp_path)
    for name, extra in (("clean", None), ("evil", "sneaked.py")):
        g("checkout", "-q", "-b", name)
        (tmp_path / f"{name}.py").write_text("x")
        g("add", f"{name}.py")
        g("-c", "user.email=other@machine", "commit", "-q", "-m", "theirs")
        g("checkout", "-q", "main")
        token = R.guard(tmp_path)
        token.update(writer=AGENT, is_person=lambda a: False)
        g("merge", "-q", "--no-ff", "--no-commit", name)
        if extra:
            (tmp_path / extra).write_text("x")
            g("add", extra)
        g("commit", "-q", "-m", "merge")
        assert R.escaped(tmp_path, token) == ([extra] if extra else [])


def test_a_run_goes_on_when_the_sync_commits_the_runners_ledger_during_a_task(tmp_path):
    g = repo(tmp_path)
    t = work(tmp_path, "Long task")

    def execute(task, plan_only, timeout):
        g("add", f"ledger/{AGENT}.jsonl")
        g("commit", "-q", "-m", "ledger: autosave before converge")
        return "finished", "ok"
    rec = go([tmp_path], execute, guard=R.guard, escaped=R.escaped)
    assert rec["tasks"][0]["outcome"] == "review" and state(tmp_path)[t]["state"] == "REVIEW"
    assert not R.held_marker(tmp_path).exists()


def test_two_names_of_one_agent_are_the_same_and_unknown_names_are_not():
    assert R.same_agent("nightshift", "nightshift-not-in-the-roster") is False
    assert R.same_agent("nobody-a", "nobody-b") is False


def test_cap_table_and_co_founder_work_never_reaches_the_agent(tmp_path):
    """The owner's rule (promise MEM-05). The old runner held to it; this one did not until 7 December 2026."""
    a = work(tmp_path, "Draft the co-founder agreement")
    b = work(tmp_path, "Tidy the figures", body="Update the cap table.", assignee=None, surface="x/", done_when="y")
    work(tmp_path, "Ordinary work")
    ex = Stand()
    go([tmp_path], ex)
    assert [t for t, _ in ex.calls] == ["Ordinary work"]
    assert set(records(tmp_path)[0]["data"]["refused"]) == {a, b}
    assert state(tmp_path)[b]["assignee"] is None and state(tmp_path)[a]["state"] == "NEXT"
