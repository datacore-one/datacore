"""Tests for the task ledger (DIP-0034). Carried over from the proof of concept (2-datacore/2-projects/ledger-poc), where they were written before the code."""
import json
import subprocess

import pytest

import taskledger as L


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def remote(tmp_path):
    r = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(r))
    return r


def clone(tmp_path, remote, name):
    d = tmp_path / name
    git(tmp_path, "clone", "-q", str(remote), str(d))
    git(d, "config", "user.name", name)
    git(d, "config", "user.email", f"{name}@sim")
    return d


def lines(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


# 1-3: files, chain, clock -------------------------------------------------

def test_append_writes_one_file_per_writer_with_chain(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac")
    t = a.add("Write the spec")
    a.set(t, state="NEXT")
    evs = lines(tmp_path / "ledger" / "gregor@mac.jsonl")
    assert [e["n"] for e in evs] == [1, 2]
    assert evs[0]["prev"] == ""
    first_line = (tmp_path / "ledger" / "gregor@mac.jsonl").read_text().splitlines()[0]
    assert evs[1]["prev"] == L.sha(first_line)
    assert evs[1]["lc"] > evs[0]["lc"]
    assert all(e["writer"] == "gregor@mac" for e in evs)


def test_task_id_is_the_hash_of_its_create_event(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac", clock=lambda: "2026-12-02T10:00:00+00:00")
    t1 = a.add("Call the accountant")
    t2 = a.add("Call the accountant")  # same title, same instant: still a different task
    created = lines(tmp_path / "ledger" / "gregor@mac.jsonl")
    assert t1 != t2 and len(t1) == 32
    assert [L.task_id(e) for e in created] == [t1, t2]
    a.set(t1, title="Call the tax adviser")  # an edit keeps the id
    assert L.state_of(tmp_path)[0][t1]["title"] == "Call the tax adviser"


def test_clock_is_one_more_than_anything_visible(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac")
    b = L.Ledger(tmp_path, "miles@nightshift")
    t = a.add("x")
    for _ in range(4):
        a.set(t, title="x")
    top = max(e["lc"] for e in lines(tmp_path / "ledger" / "gregor@mac.jsonl"))
    e = b.set(t, state="DONE")
    assert e["lc"] == top + 1


# 4-6: replay ----------------------------------------------------------------

def test_replay_builds_state_and_concurrent_set_is_decided_by_order(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac")
    t = a.add("Task", state="TODO")
    # Two writers set the same field without seeing each other: equal lc.
    ea = L.Ledger(tmp_path, "a@m1").set(t, state="NEXT")
    (tmp_path / "ledger" / "a@m1.jsonl").rename(tmp_path / "hold")
    eb = L.Ledger(tmp_path, "b@m2").set(t, state="WAITING")
    (tmp_path / "hold").rename(tmp_path / "ledger" / "a@m1.jsonl")
    assert ea["lc"] == eb["lc"]
    state, problems = L.state_of(tmp_path)
    assert problems == []
    assert state[t]["state"] == "WAITING"  # same lc: writer "b@m2" > "a@m1"
    assert state[t]["title"] == "Task"
    assert state[t]["created_by"] == "gregor@mac"


def test_claim_first_wins_release_and_final_state_free_it(tmp_path):
    g = L.Ledger(tmp_path, "gregor@mac")
    t = g.add("Job")
    L.Ledger(tmp_path, "miles@nightshift").claim(t)
    L.Ledger(tmp_path, "tris@hermes").claim(t)
    s, _ = L.state_of(tmp_path)
    assert s[t]["holder"] == "miles@nightshift"
    L.Ledger(tmp_path, "miles@nightshift").release(t)
    L.Ledger(tmp_path, "tris@hermes").claim(t)
    s, _ = L.state_of(tmp_path)
    assert s[t]["holder"] == "tris@hermes"
    g.set(t, state="DONE")  # someone other than the worker confirms DONE (owner, 2026-11-29)
    s, _ = L.state_of(tmp_path)
    assert s[t]["holder"] is None and s[t]["state"] == "DONE"


def test_release_by_non_holder_is_ignored(tmp_path):
    g = L.Ledger(tmp_path, "gregor@mac")
    t = g.add("Job")
    L.Ledger(tmp_path, "miles@nightshift").claim(t)
    L.Ledger(tmp_path, "tris@hermes").release(t)
    s, _ = L.state_of(tmp_path)
    assert s[t]["holder"] == "miles@nightshift"


def test_closed_task_stays_closed_until_deliberately_reopened(tmp_path):
    """Owner, 2026-11-29. The real history had 46 tasks where a late event touched
    a closed task (most often a completion after the task was closed)."""
    g = L.Ledger(tmp_path, "gregor@mac")
    t = g.add("Job")
    g.set(t, state="DONE")
    L.Ledger(tmp_path, "miles@nightshift").set(t, state="REVIEW", title="late")
    L.Ledger(tmp_path, "tris@hermes").claim(t)
    s, problems = L.state_of(tmp_path)
    assert (s[t]["state"], s[t]["title"], s[t]["holder"]) == ("DONE", "Job", None)
    assert sum("closed" in p for p in problems) == 2
    g.set(t, state="TODO", reopen=True)
    s, _ = L.state_of(tmp_path)
    assert s[t]["state"] == "TODO" and "reopen" not in s[t]


def test_event_on_unknown_task_is_ignored_and_reported(tmp_path):
    L.Ledger(tmp_path, "gregor@mac").set("no-such-task", state="DONE")
    s, problems = L.state_of(tmp_path)
    assert s == {}
    assert any("unknown task" in p for p in problems)


def test_render_is_deterministic_sorted_and_marked_read_only(tmp_path):
    g = L.Ledger(tmp_path, "gregor@mac")
    for title in ["b", "a", "c"]:
        g.add(title)
    s, _ = L.state_of(tmp_path)
    out = L.render(s)
    assert out.startswith("#")  # read-only header line
    assert "generated" in out.splitlines()[0].lower()
    assert out == L.render(dict(reversed(list(s.items()))))
    heads = [x for x in out.splitlines() if x.startswith("* ")]
    assert len(heads) == 3


# 7-8: the one check -----------------------------------------------------------

def test_reader_uses_valid_prefix_and_reports_the_bad_line(tmp_path):
    g = L.Ledger(tmp_path, "gregor@mac")
    t = g.add("one")
    g.set(t, title="two")
    g.set(t, title="three")
    f = tmp_path / "ledger" / "gregor@mac.jsonl"
    rows = f.read_text().splitlines()
    rows[1] = rows[1].replace('"two"', '"TAMPERED"')
    f.write_text("\n".join(rows) + "\n")
    s, problems = L.state_of(tmp_path)
    assert s[t]["title"] == "one"  # line 2 is bad, so lines 2+ are not used
    assert any("gregor@mac" in p and "line 3" in p for p in problems)


def test_writer_field_must_match_file_name(tmp_path):
    L.Ledger(tmp_path, "gregor@mac").add("x")
    f = tmp_path / "ledger" / "gregor@mac.jsonl"
    f.rename(tmp_path / "ledger" / "miles@nightshift.jsonl")
    s, problems = L.state_of(tmp_path)
    assert s == {} and problems


def test_unterminated_last_line_is_ignored_and_dropped_by_its_writer(tmp_path):
    g = L.Ledger(tmp_path, "gregor@mac")
    t = g.add("one")
    f = tmp_path / "ledger" / "gregor@mac.jsonl"
    with f.open("a") as h:
        h.write('{"id": "half-writ')  # crash mid-write
    s, problems = L.state_of(tmp_path)
    assert list(s) == [t] and problems == []
    g.set(t, title="after crash")
    _, problems = L.state_of(tmp_path)
    assert problems == []
    assert [e["n"] for e in lines(f)] == [1, 2]


def test_commit_check_allows_only_growth_of_own_file():
    old = {"ledger/a@m.jsonl": "x\n", "ledger/b@m.jsonl": "y\n"}
    assert L.check_change(old, {**old, "ledger/a@m.jsonl": "x\nz\n"}, "a@m") == []
    assert L.check_change(old, {**old, "ledger/c@m.jsonl": "q\n"}, "a@m")  # someone else's new file
    assert L.check_change(old, {**old, "ledger/b@m.jsonl": "y\nz\n"}, "a@m")  # another writer's file
    assert L.check_change(old, {**old, "ledger/a@m.jsonl": "X\nz\n"}, "a@m")  # rewrote a line
    assert L.check_change(old, {"ledger/b@m.jsonl": "y\n"}, "a@m")  # deleted own file
    assert L.check_change({}, {"ledger/a@m.jsonl": "x\n"}, "a@m") == []


# 9-10: git transport ------------------------------------------------------------

def test_two_machines_sync_and_converge(tmp_path, remote):
    m1, m2 = clone(tmp_path, remote, "m1"), clone(tmp_path, remote, "m2")
    a, b = L.Ledger(m1, "gregor@mac"), L.Ledger(m2, "miles@nightshift")
    t = a.add("shared")
    assert L.sync(m1, "gregor@mac")["pushed"]
    L.sync(m2, "miles@nightshift")
    b.claim(t)
    b.add("agent's own")
    L.sync(m2, "miles@nightshift")
    L.sync(m1, "gregor@mac")
    s1, p1 = L.state_of(m1)
    s2, p2 = L.state_of(m2)
    assert p1 == p2 == []
    assert L.render(s1) == L.render(s2)
    assert s1[t]["holder"] == "miles@nightshift"


def test_conflict_on_own_file_keeps_published_and_reappends_unpublished(tmp_path, remote):
    """The 2026-11-22 incident: a writer's log was reset after publishing."""
    m1 = clone(tmp_path, remote, "m1")
    w = L.Ledger(m1, "winston@box")
    t = w.add("one")
    L.sync(m1, "winston@box")
    w.set(t, title="two")
    w.set(t, title="three")
    L.sync(m1, "winston@box")
    git(m1, "reset", "-q", "--hard", "HEAD~1")  # back before the second publish
    git(m1, "update-ref", "refs/remotes/origin/main", "HEAD")  # forget it was published
    w.add("written after the reset")
    r = L.sync(m1, "winston@box")
    assert r["repaired"]
    s, problems = L.state_of(m1)
    assert problems == []
    assert s[t]["title"] == "three"
    assert any(v["title"] == "written after the reset" for v in s.values())
    assert L.check(m1) == []


def test_two_machines_configured_as_one_writer_heal_without_loss(tmp_path, remote):
    """The forked-log incident: two machines appending as the same writer."""
    m1, m2 = clone(tmp_path, remote, "m1"), clone(tmp_path, remote, "m2")
    t1 = L.Ledger(m1, "winston@box").add("from m1")
    t2 = L.Ledger(m2, "winston@box").add("from m2")
    L.sync(m1, "winston@box")
    L.sync(m2, "winston@box")
    L.sync(m1, "winston@box")
    for m in (m1, m2):
        s, problems = L.state_of(m)
        assert problems == []
        assert {t1, t2} <= set(s)
    assert L.render(L.state_of(m1)[0]) == L.render(L.state_of(m2)[0])


def test_writes_under_the_old_name_are_kept_aside_when_a_machine_changes_its_name(tmp_path, remote):
    """Owner, 2026-11-29: sync before changing a writer name; if not, nothing is discarded.
    The simulation lost 1-2 events a week here (findings/fork_switch_back.py)."""
    m = clone(tmp_path, remote, "plur-claw")
    wrong = L.Ledger(m, "tris@hermes")
    wrong.add("synced under the wrong name")
    L.sync(m, "tris@hermes")
    wrong.add("not synced before the name was put right")
    r = L.sync(m, "data@plur-claw")
    assert any("tris@hermes" in x for x in r["refused"])
    kept = list((m / "ledger-refused").glob("*"))
    assert len(kept) == 1 and "not synced before the name was put right" in kept[0].read_text()
    assert "ledger-refused" not in git(m, "ls-files")


def test_the_worker_does_not_approve_its_own_work(tmp_path):
    """Owner, 2026-11-29. The real history had more than 300 such attempts by agents."""
    g = L.Ledger(tmp_path, "gregor@mac")
    miles = L.Ledger(tmp_path, "miles@nightshift")
    t = g.add("Job")
    miles.claim(t)
    miles.set(t, state="DONE")
    s, problems = L.state_of(tmp_path)
    assert s[t]["state"] == "TODO" and s[t]["worker"] == "miles@nightshift"
    assert any("own work" in p for p in problems)
    miles.set(t, state="REVIEW")
    miles.release(t)
    miles.set(t, state="DONE")  # releasing first does not make it someone else's work
    assert L.state_of(tmp_path)[0][t]["state"] == "REVIEW"
    g.set(t, state="DONE")
    s, _ = L.state_of(tmp_path)
    assert (s[t]["state"], s[t]["holder"], s[t]["worker"]) == ("DONE", None, "miles@nightshift")


def test_clock_reads_only_the_last_line_of_each_file(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac")
    t = a.add("x")
    for _ in range(3):
        a.set(t, title="y")
    assert L.visible_clock(tmp_path) == 4
    f = tmp_path / "ledger" / "gregor@mac.jsonl"
    with f.open("a") as h:
        h.write('{"half')  # a crash tail is not a clock reading
    assert L.visible_clock(tmp_path) == 4


def test_writer_repairs_its_own_file_after_someone_else_edits_it(tmp_path, remote):
    """A careless hand edit of another writer's log, committed around the check."""
    m1, m2 = clone(tmp_path, remote, "m1"), clone(tmp_path, remote, "m2")
    miles = L.Ledger(m1, "miles@nightshift")
    t = miles.add("one")
    miles.set(t, title="two")
    miles.set(t, title="three")
    L.sync(m1, "miles@nightshift")
    L.sync(m2, "data@plur-claw")
    f = m2 / "ledger" / "miles@nightshift.jsonl"
    f.write_text(f.read_text().replace('"two"', '"TAMPERED"'))
    git(m2, "commit", "-q", "-am", "hand edit")  # around the ledger's own commit check
    git(m2, "push", "-q", "origin", "HEAD:main")
    assert L.check(m2)  # readers see it
    r = L.sync(m1, "miles@nightshift")
    assert r["repaired"]
    L.sync(m2, "data@plur-claw")
    for m in (m1, m2):
        s, problems = L.state_of(m)
        assert problems == [] and s[t]["title"] == "three"


def test_writer_repairs_an_edit_of_its_last_line(tmp_path, remote):
    """Found by the simulation: an edited last line breaks no chain."""
    m1, m2 = clone(tmp_path, remote, "m1"), clone(tmp_path, remote, "m2")
    t = L.Ledger(m1, "gregor@dayshift").add("original")
    L.sync(m1, "gregor@dayshift")
    L.sync(m2, "data@plur-claw")
    f = m2 / "ledger" / "gregor@dayshift.jsonl"
    f.write_text(f.read_text().replace('"original"', '"EDITED"'))
    git(m2, "commit", "-q", "-am", "hand edit")
    git(m2, "push", "-q", "origin", "HEAD:main")
    assert L.check(m2) == []  # the chain cannot see it
    assert L.sync(m1, "gregor@dayshift")["repaired"]
    L.sync(m2, "data@plur-claw")
    for m in (m1, m2):
        assert L.state_of(m)[0][t]["title"] == "original"


# decided 2026-12-02: key, repeat, the log ---------------------------------------

def test_a_refused_suggestion_does_not_come_back(tmp_path):
    a = L.Ledger(tmp_path, "winston@box")
    t = a.add("Write the quarterly note", key="k-quarterly")
    with pytest.raises(ValueError):
        a.add("Write the quarterly note", key="k-quarterly")  # still open
    L.Ledger(tmp_path, "gregor@mac").set(t, state="CANCELLED")
    with pytest.raises(ValueError):
        a.add("Write the quarterly note", key="k-quarterly")  # refused once, refused for good
    assert a.add("Another note", key="k-other")


def test_closing_a_repeating_task_creates_the_next_occurrence(tmp_path):
    g = L.Ledger(tmp_path, "gregor@mac", clock=lambda: "2026-12-09T08:00:00+00:00")
    first = g.add("Weekly review", scheduled="2026-12-07", repeat="+1w", tags="review")
    g.set(first, state="DONE")
    s, _ = L.state_of(tmp_path)
    nxt = [t for t in s.values() if t.get("series") == first]
    assert len(nxt) == 1 and nxt[0]["scheduled"] == "2026-12-14" and nxt[0]["state"] == "TODO"
    assert nxt[0]["tags"] == "review" and s[first]["state"] == "DONE"
    daily = g.add("Stretch", scheduled="2026-12-01", repeat=".+1d")
    g.set(daily, state="DONE")  # from the completion date
    later = g.add("Water plants", scheduled="2026-11-01", repeat="++1w")
    g.set(later, state="DONE")  # moved on until it is in the future
    s, _ = L.state_of(tmp_path)
    by_series = {t["series"]: t for t in s.values() if t.get("series")}
    assert by_series[daily]["scheduled"] == "2026-12-10"
    assert by_series[later]["scheduled"] == "2026-12-13"
    g.set(by_series[first]["id"], repeat=None)
    g.set(by_series[first]["id"], state="DONE")  # the series has ended
    assert len([t for t in L.state_of(tmp_path)[0].values() if t.get("series") == first]) == 1


def test_an_agents_review_creates_the_next_occurrence_too(tmp_path):
    m = L.Ledger(tmp_path, "miles@nightshift", clock=lambda: "2026-12-07T03:00:00+00:00")
    t = m.add("Weekly backup check", scheduled="2026-12-07", repeat="+1w", assignee="miles")
    m.claim(t)
    m.set(t, state="REVIEW")
    s, _ = L.state_of(tmp_path)
    assert [x["scheduled"] for x in s.values() if x.get("series") == t] == ["2026-12-14"]


def test_the_log_is_kept_beside_the_ledger_and_never_replayed(tmp_path):
    a = L.Ledger(tmp_path, "miles@nightshift", clock=lambda: "2026-12-07T03:00:00+00:00")
    t = a.add("Run the backup")
    log = L.Log(tmp_path, "miles@nightshift", clock=lambda: "2026-12-07T03:05:00+00:00")
    log.write("job.verdict", {"job": "backup", "ok": True}, task=t)
    log.write("spend", {"usd": 0.12})
    path = tmp_path / "log" / "miles@nightshift" / "2026-12.jsonl"
    entries = lines(path)
    assert [e["n"] for e in entries] == [1, 2] and entries[1]["prev"] == L.sha(path.read_text().splitlines()[0])
    assert entries[0]["task"] == t
    assert list(L.state_of(tmp_path)[0]) == [t]
    assert L.check(tmp_path) == []
    path.write_text(path.read_text().replace('"usd":0.12', '"usd":9.99'))
    assert L.check(tmp_path) == []  # last line edit: the chain only covers earlier lines
    log.write("spend", {"usd": 0.01})
    path.write_text(path.read_text().replace('"ok":true', '"ok":false'))
    assert any("chain broken" in p for p in L.check(tmp_path))


def test_printed_list_has_structure_dates_and_properties_and_org_workspace_reads_it(tmp_path):
    clock = iter(["2026-12-01T09:00:00+00:00", "2026-12-01T09:01:00+00:00", "2026-12-01T09:02:00+00:00",
                  "2026-11-20T10:00:00+00:00", "2026-11-21T10:00:00+00:00",
                  "2026-12-02T08:00:00+00:00"])
    g = L.Ledger(tmp_path, "gregor@mac", clock=lambda: next(clock))
    epic = g.add("Datacore in a box", state="NEXT", priority="B", tags=["datacore", "AI"],
                 scheduled="2026-12-07", properties={"DONE_WHEN": "A clean machine joins\nfrom the docs alone"})
    child = g.add("No owner-specific paths", parent=epic, body="Look in setup scripts.\nThen the chart.")
    g.set(child, assignee="miles")
    old = g.add("Closed long ago")
    g.set(old, state="DONE")  # closed 2026-11-21: older than a day, not printed
    recent = g.add("Closed today")
    s, _ = L.state_of(tmp_path)
    assert s[old]["closed"] == "2026-11-21T10:00:00+00:00" and s[epic]["created"] == "2026-12-01T09:00:00+00:00"
    s[recent]["state"], s[recent]["closed"] = "DONE", "2026-12-02T07:00:00+00:00"
    out = L.render(s, header="#+TITLE: Team Actions", now="2026-12-02T08:30:00+00:00")
    assert "Closed long ago" not in out and "* DONE Closed today" in out
    assert "  CLOSED: [2026-12-02 Wed 07:00]" in out
    assert f"""* NEXT [#B] Datacore in a box  :datacore:AI:
  SCHEDULED: <2026-12-07 Mon>
  :PROPERTIES:
  :ID: {epic}
  :CREATED: [2026-12-01 Tue 09:00]
  :DONE_WHEN: |
  :   A clean machine joins
  :   from the docs alone
  :END:
** TODO No owner-specific paths
  :PROPERTIES:
  :ID: {child}
  :CREATED: [2026-12-01 Tue 09:01]
  :ASSIGNEE: miles
  :END:
  Look in setup scripts.
  Then the chart.
""" in out
    from org_workspace import OrgWorkspace
    f = tmp_path / "next_actions.org"
    f.write_text(out)
    ws = OrgWorkspace()
    ws.load(str(f))
    node = ws.find_by_id(child)
    assert node.todo == "TODO" and node.parent.id() == epic
    assert ws.find_by_id(epic).get_property("DONE_WHEN").splitlines() == ["A clean machine joins", "from the docs alone"]
    assert set(ws.find_by_id(epic).tags) == {"datacore", "AI"}


def test_a_heading_without_a_state_prints_as_a_plain_heading_with_its_tasks(tmp_path):
    """Area headings ("Operations") exist in every space's task list; seen in production."""
    a = L.Ledger(tmp_path, "gregor@mac")
    area = a.add("Operations", state=None)
    a.add("Renew the domain", state="NEXT", parent=area)
    text = L.render(L.state_of(tmp_path)[0])
    assert "\n* Operations\n" in text
    assert "\n** NEXT Renew the domain\n" in text
    assert "None" not in text


def test_a_task_created_already_closed_or_in_review_keeps_its_closed_time_and_worker(tmp_path):
    """Migration writes one create per old task; a closed task keeps when it closed, and a task
    waiting for review keeps who worked on it, so that worker still cannot approve it."""
    m = L.Ledger(tmp_path, "migration@mac", clock=lambda: "2026-08-10T09:00:00+00:00")
    m.append("create", "org-old-1", {"title": "Old done", "state": "DONE", "closed": "2026-09-01T10:00:00+00:00"})
    m.append("create", "org-old-2", {"title": "Old review", "state": "REVIEW", "worker": "miles@legacy"})
    state = L.state_of(tmp_path)[0]
    assert state["org-old-1"]["closed"] == "2026-09-01T10:00:00+00:00"
    assert state["org-old-1"]["created"] == "2026-08-10T09:00:00+00:00"
    assert state["org-old-2"]["worker"] == "miles@legacy"
    L.Ledger(tmp_path, "miles@dayshift").set("org-old-2", state="DONE")
    assert L.state_of(tmp_path)[0]["org-old-2"]["state"] == "REVIEW"  # same actor, other machine


def test_the_worker_is_an_actor_not_a_machine(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac")
    t = a.add("Write the post", state="NEXT")
    L.Ledger(tmp_path, "tris@box").claim(t)
    L.Ledger(tmp_path, "tris@box").set(t, state="REVIEW")
    L.Ledger(tmp_path, "tris@laptop").set(t, state="DONE")
    state, problems = L.state_of(tmp_path)
    assert state[t]["state"] == "REVIEW" and any("own work" in p for p in problems)


def test_org_stamps_are_stored_as_iso_dates(tmp_path):
    """Old writers wrote org stamps (<2026-09-09 Wed>, <2026-08-10 Mon 15:00>); seen in production."""
    assert L.iso_date("<2026-09-09 Wed>") == "2026-09-09"
    assert L.iso_date("<2026-08-10 Mon 15:00>") == "2026-08-10T15:00"
    assert L.iso_date("2026-08-20") == "2026-08-20"
    a = L.Ledger(tmp_path, "gregor@mac")
    t = a.add("Call", scheduled="<2026-09-09 Wed>")
    a.set(t, deadline="<2026-09-11 Fri 18:00>")
    task = L.state_of(tmp_path)[0][t]
    assert (task["scheduled"], task["deadline"]) == ("2026-09-09", "2026-09-11T18:00")
    assert "SCHEDULED: <2026-09-09 Wed>" in L.render(L.state_of(tmp_path)[0])


def test_an_area_heading_with_no_open_task_under_it_is_not_printed(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac")
    a.add("Business", state=None)
    area = a.add("Engineering", state=None)
    a.add("Fix the build", state="NEXT", parent=area)
    text = L.render(L.state_of(tmp_path)[0])
    assert "* Engineering" in text and "Business" not in text


def test_an_area_inside_an_area_keeps_both_headings_when_work_sits_under_it(tmp_path):
    a = L.Ledger(tmp_path, "gregor@mac")
    outer = a.add("Engineering", state=None)
    inner = a.add("Infrastructure", state=None, parent=outer)
    a.add("Renew the certificate", state="NEXT", parent=inner)
    text = L.render(L.state_of(tmp_path)[0])
    assert "\n* Engineering\n" in text and "\n** Infrastructure\n" in text and "*** NEXT Renew" in text


# Review of 3 December: what going live needs ------------------------------

def test_the_door_refuses_a_date_the_list_cannot_print(tmp_path):
    """One unreadable date would stop the whole printed list; it is refused at the door, nothing written."""
    g = L.Ledger(tmp_path, "gregor@mac")
    with pytest.raises(ValueError):
        g.add("Call the bank", scheduled="next friday")
    t = g.add("Call the bank", scheduled="<2026-12-11 Fri 9:30>")
    assert L.state_of(tmp_path)[0][t]["scheduled"] == "2026-12-11T09:30"
    with pytest.raises(ValueError):
        g.set(t, deadline="<2026-12-11 Fri +1w>")
    assert len((tmp_path / "ledger" / "gregor@mac.jsonl").read_text().splitlines()) == 1
    g.set(t, deadline=None)  # clearing a date is allowed


def test_a_writer_is_named_actor_at_machine_and_stays_inside_the_ledger_folder(tmp_path):
    for bad in ("gregor", "../x@mac", "a@b/c", "a b@mac", ""):
        with pytest.raises(ValueError):
            L.Ledger(tmp_path, bad)
        with pytest.raises(ValueError):
            L.Log(tmp_path, bad)
    assert not (tmp_path / "x@mac.jsonl").exists()


def test_the_log_drops_a_crash_tail_before_appending(tmp_path):
    log = L.Log(tmp_path, "miles@dayshift", clock=lambda: "2026-12-03T03:05:00+00:00")
    log.write("run.started", {"job": "overnight"})
    path = tmp_path / "log" / "miles@dayshift" / "2026-12.jsonl"
    path.write_text(path.read_text() + '{"id": "half')
    log.write("run.finished", {"job": "overnight"})
    assert L.check(tmp_path) == []
    assert [e["type"] for e in lines(path)] == ["run.started", "run.finished"]


def test_print_replaces_the_list_in_one_step(tmp_path, monkeypatch):
    """Readers (the app, the GTD tools) must never see half a list."""
    L.Ledger(tmp_path, "gregor@mac").add("One")
    out = tmp_path / "org" / "next_actions.org"
    out.parent.mkdir()
    out.write_text("old list\n")
    replaced = []
    real = L.os.replace
    monkeypatch.setattr(L.os, "replace", lambda a, b: (replaced.append((str(a), str(b))), real(a, b)))
    assert L.main(["--space", str(tmp_path), "print", "--out", str(out)]) == 0
    assert replaced and replaced[0][1] == str(out)
    assert "* TODO One" in out.read_text()
    assert [p.name for p in out.parent.iterdir()] == ["next_actions.org"]


def test_who_created_a_task_cannot_be_changed_later(tmp_path):
    t = L.Ledger(tmp_path, "migration@mac").add("Migrated", author="gregor")
    L.Ledger(tmp_path, "miles@dayshift").set(t, author="miles")
    state, problems = L.state_of(tmp_path)
    assert state[t]["author"] == "gregor"
    assert any("author cannot be set" in p for p in problems)


def test_commit_own_skips_gitignored_nightshift_view(tmp_path):
    """Spaces whose .gitignore excludes org/nightshift.org must still sync their ledger and logs."""
    L.git(tmp_path, "init", "-q")
    L.git(tmp_path, "config", "user.email", "t@example.invalid")
    L.git(tmp_path, "config", "user.name", "Test")
    (tmp_path / ".gitignore").write_text("org/nightshift.org\n", encoding="utf-8")
    L.git(tmp_path, "add", ".gitignore")
    L.git(tmp_path, "commit", "-qm", "init")
    (tmp_path / "org").mkdir()
    (tmp_path / "org" / "nightshift.org").write_text("# Generated from the ledger\n", encoding="utf-8")
    L.Log(tmp_path, "nightshift@dayshift").write("run.started", {"job": "overnight"})
    res = L.commit_own(tmp_path, "nightshift@dayshift")
    assert res["refused"] == []
    committed = L.git(tmp_path, "ls-files").stdout.splitlines()
    assert "org/nightshift.org" not in committed
    assert any(p.startswith("log/nightshift@dayshift/") for p in committed)


def test_commit_own_keeps_updating_tracked_even_if_gitignored_nightshift_view(tmp_path):
    """If org/nightshift.org is already tracked, git add still updates it cleanly."""
    L.git(tmp_path, "init", "-q")
    L.git(tmp_path, "config", "user.email", "t@example.invalid")
    L.git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "org").mkdir()
    (tmp_path / "org" / "nightshift.org").write_text("# Generated from the ledger\nold\n", encoding="utf-8")
    L.git(tmp_path, "add", "org/nightshift.org")
    L.git(tmp_path, "commit", "-qm", "track view")
    (tmp_path / ".gitignore").write_text("org/nightshift.org\n", encoding="utf-8")
    L.git(tmp_path, "add", ".gitignore")
    L.git(tmp_path, "commit", "-qm", "ignore view later")
    (tmp_path / "org" / "nightshift.org").write_text("# Generated from the ledger\nnew\n", encoding="utf-8")
    res = L.commit_own(tmp_path, "nightshift@dayshift")
    assert res["refused"] == []
    assert "new" in L.git(tmp_path, "show", "HEAD:org/nightshift.org").stdout
