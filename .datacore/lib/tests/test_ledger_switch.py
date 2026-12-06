"""Phase E: one switch per space (.datacore/ledger-phase says `taskledger`), read in one place.
Written before the code (owner goal and direction, 6 December 2026: consolidate, do not bridge)."""
from pathlib import Path

import taskledger as L


def switch(space, value="taskledger"):
    (space / ".datacore").mkdir(parents=True, exist_ok=True)
    (space / ".datacore" / "ledger-phase").write_text(value + "\n")


def test_a_space_is_switched_only_when_its_marker_says_taskledger(tmp_path):
    assert not L.switched(tmp_path)
    for old in ("0", "1"):
        switch(tmp_path, old)
        assert not L.switched(tmp_path)
    switch(tmp_path)
    assert L.switched(tmp_path)


def test_the_old_projection_hands_a_switched_space_to_the_new_printer(tmp_path):
    import ledger_project_org as P
    switch(tmp_path)
    (tmp_path / ".datacore" / "ledger-org-header").write_text("#+TITLE: Next actions\n")
    t = L.Ledger(tmp_path, "gregor@mac").add("Printed by the new ledger", state="NEXT")
    assert P.phase(tmp_path) == 2
    out = P.project_space(tmp_path)
    text = (tmp_path / "org" / "next_actions.org").read_text()
    assert "Printed by the new ledger" in text and t in text and text.splitlines()[1] == "#+TITLE: Next actions" and "Read-only" in text.splitlines()[0]
    assert "taskledger" in out


def test_the_import_of_hand_edits_never_touches_a_switched_space(tmp_path):
    import ledger_ingest_org as I
    switch(tmp_path)
    (tmp_path / "org").mkdir()
    (tmp_path / "org" / "next_actions.org").write_text("* TODO A hand edit\n")
    assert I.sync_state(tmp_path, actor="gregor") == {"dismissed": 0, "updated": 0, "switched": True}
    assert not (tmp_path / ".datacore" / "events").exists()


def test_a_switched_space_has_read_only_lists(tmp_path):
    import org_readonly
    switch(tmp_path)
    assert org_readonly.enabled(tmp_path)


# --- the task tools write a switched space through the one door ------------------------------

import json
import os
import subprocess
import sys

ADAPTER = Path(__file__).resolve().parent.parent / "org_workspace_adapter.py"


def tool(*args, env_writer="mac@mac"):
    env = {**os.environ, "DATACORE_LEDGER_WRITER": env_writer}
    p = subprocess.run([sys.executable, str(ADAPTER), *args], capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr[-800:]
    return json.loads(p.stdout)


def printed_space(tmp_path):
    import ledger_project_org as P
    space = tmp_path / "2-sp"
    switch(space)
    t = L.Ledger(space, "gregor@mac").add("Existing task", state="NEXT", tags=["AI"])
    P.project_space(space)
    return space, t


def test_the_task_tool_updates_and_completes_through_the_new_ledger(tmp_path):
    space, t = printed_space(tmp_path)
    org = str(space / "org" / "next_actions.org")
    tool("update", "--file", org, "--id", t, "--state", "WAITING", "--property", "WAITING_FOR=the owner")
    s = L.state_of(space)[0][t]
    assert s["state"] == "WAITING" and (s.get("properties") or {}).get("WAITING_FOR") == "the owner"
    tool("complete", "--file", org, "--id", t)
    assert L.state_of(space)[0][t]["state"] == "DONE"
    assert not (space / ".datacore" / "events").exists()  # nothing written to the old ledger
    assert all(e["writer"] in ("gregor@mac", "mac@mac") for e in L.load(space)[0])
    assert "Existing task" in (space / "org" / "next_actions.org").read_text()


def test_a_task_the_tool_adds_to_a_switched_list_keeps_its_id(tmp_path):
    space, _ = printed_space(tmp_path)
    out = tool("add", "--allow-any-file", "--file", str(space / "org" / "next_actions.org"),
               "--heading", "Added by the tool", "--state", "TODO", "--property", "DONE_WHEN=a check")
    s = L.state_of(space)[0]
    assert out["id"] in s and s[out["id"]]["title"] == "Added by the tool"
    assert (s[out["id"]].get("properties") or {}).get("DONE_WHEN") == "a check"


def test_the_printed_list_keeps_a_task_closed_today(tmp_path):
    """Found while porting: neither caller passed `now`, so a finished task vanished at once."""
    t = L.Ledger(tmp_path, "gregor@mac").add("Closed today", state="NEXT")
    L.Ledger(tmp_path, "gregor@mac").set(t, state="CANCELLED")
    assert "Closed today" in L.printed(tmp_path)


# --- the fence: in a switched space the old ledger neither takes task writes nor answers state ----

def test_the_old_writer_refuses_task_events_in_a_switched_space(tmp_path, monkeypatch):
    import pytest
    from ledger.log import EventLog, LedgerSwitched
    monkeypatch.setenv("DATACORE_LEDGER_SIGN", "0")
    switch(tmp_path)
    log = EventLog(tmp_path, "mac", sign=False)
    with pytest.raises(LedgerSwitched):
        log.append("item.create", {"id": "x1", "title": "Should go to the task ledger"})
    assert not list((tmp_path / ".datacore").glob("events/*.jsonl"))


def test_the_old_writers_telemetry_goes_to_the_task_ledgers_log(tmp_path):
    from ledger.log import EventLog
    switch(tmp_path)
    EventLog(tmp_path, "mac", sign=False).append("metric.attest", {"metric": "job.ok", "value": 1})
    lines = [l for p in (tmp_path / "log").rglob("*.jsonl") for l in p.read_text().splitlines()]
    assert len(lines) == 1 and json.loads(lines[0])["type"] == "metric.attest"
    assert not list((tmp_path / ".datacore").glob("events/*.jsonl"))


def test_the_old_state_reader_refuses_a_switched_space(tmp_path):
    import pytest
    from ledger.hub import authoritative_state
    from ledger.log import LedgerSwitched
    switch(tmp_path)
    with pytest.raises(LedgerSwitched):
        authoritative_state(tmp_path)


# --- repair intake: one door method, "add unless one is open under this key" ------------------

def test_ensure_adds_once_per_key_and_never_refiles_a_declined_one(tmp_path):
    led = L.Ledger(tmp_path, "mac@mac")
    a, new = led.ensure("Repair: x", key="repair:x", state="TODO")
    b, again = led.ensure("Repair: x", key="repair:x", state="TODO")
    assert new and not again and a == b
    led.set(a, state="CANCELLED")
    c, filed = led.ensure("Repair: x", key="repair:x", state="TODO")
    assert c == a and not filed  # the owner declined it: it does not come back


def test_morning_repair_files_into_a_switched_space_once(tmp_path, monkeypatch):
    import jobs.autofix
    import morning_repair as M
    switch(tmp_path)
    monkeypatch.setattr(jobs.autofix, "_space", lambda root: tmp_path)
    monkeypatch.setattr(M, "_repairer", lambda: "miles")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    f = {"id": "unit-foo", "kind": "unit", "title": "Unit foo failed", "evidence": "exit 1"}
    iid = M.delegate(dict(f), "2026-12-06")
    t = L.state_of(tmp_path)[0][iid]
    assert t["assignee"] == "miles" and t["key"] == "repair:unit-foo" and "unit-foo" in t["check"]
    g = dict(f)
    assert M.delegate(g, "2026-12-06") == iid and g.get("reused")
    assert not (tmp_path / ".datacore" / "events").exists()
    L.Ledger(tmp_path, "miles@dayshift").set(iid, state="WAITING", waiting_for="a person: the check failed 3 times (x)")
    assert M._dead_lettered(iid)


def test_autofix_breaker_and_open_repair_read_the_runners_failure_count(tmp_path, monkeypatch):
    import jobs.autofix as A
    switch(tmp_path)
    monkeypatch.setattr(A, "_space", lambda root: tmp_path)
    led = L.Ledger(tmp_path, "mac@mac")
    tid, _ = led.ensure("Repair x", key="autofix:x:fp1", assignee="miles", tags=["AI"])
    assert A.open_repair(tmp_path, "x", "fp1") == tid
    assert A.breaker(tmp_path, "x", "fp1")["open"] is False
    L.Ledger(tmp_path, "miles@dayshift").set(tid, failures=3, state="WAITING",
                                             waiting_for="a person: the check failed 3 times (y)")
    b = A.breaker(tmp_path, "x", "fp1")
    assert b["open"] is True and b["attempts"] == 3
    A.reset_breaker(tmp_path, "x", reason="fixed the cause", actor="mac@mac")
    t = L.state_of(tmp_path)[0][tid]
    assert t["state"] == "NEXT" and not t.get("failures") and A.breaker(tmp_path, "x", "fp1")["open"] is False
    assert not (tmp_path / ".datacore" / "events").exists()


# --- the delegation watcher reads a switched space from the task ledger --------------------------

def test_the_watcher_finds_gaps_in_a_switched_space(tmp_path):
    import datetime as dt
    import delegation_watch as W
    root = tmp_path
    space = root / "2-datacore"
    switch(space)
    owner, agent = L.Ledger(space, "gregor@mac"), L.Ledger(space, "miles@dayshift")
    nobody = owner.add("AI work for nobody", state="NEXT", tags=["AI"])
    waiting = owner.add("Assigned, never picked up", state="NEXT", tags=["AI"], assignee="miles",
                        scheduled="2026-12-01")
    held = owner.add("Claimed long ago", state="NEXT", tags=["AI"], assignee="miles")
    agent.claim(held)
    gave = owner.add("Handed back", state="NEXT", tags=["AI"], assignee="miles")
    agent.set(gave, state="WAITING", waiting_for="a person: the check failed 3 times (exit 1)")
    owner.add("The owner's own", state="NEXT", assignee="gregor")
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
    kinds = lambda name: {"gregor": "human", "miles": "agent"}.get(name)
    found, errors = W.scan(root, now_ms=int(later.timestamp() * 1000), kind_of=kinds)
    by = {g["id"]: g["kind"] for g in found}
    assert errors == {}
    assert by == {nobody: "no_assignee", waiting: "not_picked_up", held: "stuck", gave: "gave_up"}
    rows = W.who_has_what(W.states(root)[0], now_ms=int(later.timestamp() * 1000))
    assert {r["id"] for r in rows} >= {waiting, held}


def test_continue_finds_continuation_tasks_in_a_switched_space(tmp_path):
    import continuation_tasks as C
    switch(tmp_path)
    t = L.Ledger(tmp_path, "gregor@mac").add("Resume the switch", state="NEXT", tags=["continuation"],
                                            properties={"BOOTSTRAP": "read the phase E report"})
    L.Ledger(tmp_path, "gregor@mac").add("Not a continuation", state="NEXT", tags=["x"])
    found = C.from_ledger(tmp_path)
    assert [(f["id"], f["bootstrap"], f["state"]) for f in found] == [(t, "read the phase E report", "NEXT")]


def test_ledger_health_judges_a_switched_space_by_the_task_ledgers_check(tmp_path):
    import ledger_health as H
    space = tmp_path / "2-datacore"
    switch(space)
    (space / ".datacore" / "config.yaml").write_text("{}\n")  # every real space has one; discovery needs it
    L.Ledger(space, "gregor@mac").add("A task", state="NEXT")
    L.Ledger(space, "gregor@mac").add("A second task", state="NEXT")  # a change shows in the next line's link
    rows = []
    r = H.check(tmp_path, per_space=rows)
    assert r["ok"] is True and r["spaces_verified"] == 1 and ("2-datacore", "ok") in rows
    path = space / L.DIR / "gregor@mac.jsonl"
    path.write_text(path.read_text().replace("A task", "A changed task"))  # a changed line breaks the chain
    rows = []
    r = H.check(tmp_path, per_space=rows)
    assert r["ok"] is False and ("2-datacore", "broken") in rows


# --- the hourly cycle syncs a switched space: each changed writer's own files, once, safely -------

def bare_and_clone(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    space = tmp_path / "2-sp"
    g = lambda *a: subprocess.run(["git", "-c", "commit.gpgsign=false", *a], cwd=space, check=True,
                                  capture_output=True, text=True)
    space.mkdir()
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    switch(space)
    g("add", ".datacore")
    g("commit", "-q", "-m", "space")
    g("remote", "add", "origin", str(origin))
    g("push", "-q", "origin", "main")
    return space, origin, g


def test_the_cycle_syncs_each_changed_writer_and_its_log(tmp_path):
    space, origin, g = bare_and_clone(tmp_path)
    L.Ledger(space, "mac@mac").add("By the task tool", state="NEXT")
    L.Ledger(space, "miles@dayshift").add("By the runner", state="NEXT")
    L.Log(space, "miles@dayshift").write("run", {"tasks": []})
    out = L.cycle(space)
    assert sorted(out["synced"]) == ["mac@mac", "miles@dayshift"] and not out["refused"]
    published = subprocess.run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=origin,
                               capture_output=True, text=True).stdout
    assert "ledger/mac@mac.jsonl" in published and "ledger/miles@dayshift.jsonl" in published
    assert "log/miles@dayshift/" in published


def test_the_cycle_never_syncs_a_space_off_main(tmp_path):
    space, origin, g = bare_and_clone(tmp_path)
    g("checkout", "-q", "-b", "feature")
    L.Ledger(space, "mac@mac").add("Waits", state="NEXT")
    out = L.cycle(space)
    assert "feature" in out["refused"] and out["synced"] == []


def test_a_sync_never_deletes_another_writers_uncommitted_file(tmp_path):
    """Found by the cycle test: a sync by one writer deleted another local writer's new, uncommitted ledger
    file (the owner's rule of 29 November: nothing is discarded). It is set aside instead, never lost."""
    space, origin, g = bare_and_clone(tmp_path)
    L.Ledger(space, "miles@dayshift").add("Not yet committed", state="NEXT")
    r = L.sync(space, "mac@mac")
    kept = [p.read_text() for p in (space / "ledger-refused").glob("*")] if (space / "ledger-refused").exists() else []
    on_disk = (space / L.DIR / "miles@dayshift.jsonl")
    assert (on_disk.exists() and "Not yet committed" in on_disk.read_text()) or any("Not yet committed" in k for k in kept)


def test_the_hourly_script_syncs_and_prints_a_switched_space_and_leaves_the_others_as_they_were(tmp_path):
    import shutil
    lib = Path(__file__).resolve().parents[1]
    scripts, root, state, trace = tmp_path / "scripts", tmp_path / "data", tmp_path / "state", tmp_path / "trace"
    scripts.mkdir()
    for name, marker in (("2-datacore", "taskledger"), ("9-old", "1")):
        space = root / name
        (space / ".datacore/events").mkdir(parents=True)
        (space / ".git").mkdir()
        (space / ".datacore/ledger-phase").write_text(marker + "\n")
    shutil.copyfile(lib / "ledger_phase1_cycle.sh", scripts / "cycle.sh")
    shutil.copyfile(lib / "runtime_shell.sh", scripts / "runtime_shell.sh")
    stub = ("import os, sys\nopen(os.environ['AUDIT_TRACE'], 'a').write('{name} ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "print('{{\"ok\": true}}')\n")
    for name in ("ledger_transport", "taskledger", "ledger_ingest_org", "ledger_project_org"):
        (scripts / f"{name}.py").write_text(stub.format(name=name))
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state), DATACORE_PYTHON=sys.executable,
               AUDIT_TRACE=str(trace))
    proc = subprocess.run(["bash", str(scripts / "cycle.sh")], env=env, capture_output=True, text=True, timeout=60)
    lines = trace.read_text().splitlines()
    assert any(l.startswith("taskledger") and "2-datacore" in l and "cycle" in l for l in lines), proc.stdout
    assert not any(l.startswith("ledger_transport") and "2-datacore" in l for l in lines)
    assert any(l.startswith("ledger_project_org") and "2-datacore" in l for l in lines)
    assert any(l.startswith("ledger_transport") and "9-old" in l for l in lines)
    assert any(l.startswith("ledger_project_org") and "9-old" in l for l in lines)


def test_the_decision_board_accepts_a_current_switched_list_and_refuses_a_stale_one(tmp_path):
    import pytest
    import gtd_decision_board as B
    import ledger_project_org as P
    space, t = printed_space(tmp_path)
    org = space / "org" / "next_actions.org"
    current = B._authority([str(org.resolve())], require_projection=True)[str(org.resolve())]
    assert current["phase"] == 2 and current["root"]
    L.Ledger(space, "gregor@mac").add("Added after the print", state="NEXT")
    with pytest.raises(ValueError):
        B._authority([str(org.resolve())], require_projection=True)
    P.project_space(space)
    assert B._authority([str(org.resolve())], require_projection=True)


def test_the_old_claim_loop_leaves_a_switched_space_to_taskrun(tmp_path, capsys):
    import ledger_claim
    switch(tmp_path)
    assert ledger_claim.main(["--space", str(tmp_path), "--actor", "miles"], transport=None) == 0
    assert "taskrun" in capsys.readouterr().out
    assert not (tmp_path / ".datacore" / "events").exists()


# --- telemetry: job verifications in a switched space come from the task ledger's log ------------

def test_job_verifications_in_a_switched_space_are_read_from_its_log(tmp_path):
    import time
    import job_attestations as J
    space = tmp_path / "2-datacore"
    switch(space)
    L.Log(space, "miles@dayshift").write("metric.attest", {"metric": "job.verify", "job": "nightly-x",
                                                           "ok": True, "failures": []})
    registry = tmp_path / "principals.yaml"  # its own roster: CI has no identity file in HOME (Gates, 6 December)
    registry.write_text("principals:\n  miles:\n    kind: agent\n    writes_as: [miles@dayshift]\n")
    latest = J.latest_jobs(tmp_path, time.time() + 60, registry=registry)
    assert latest["miles"]["nightly-x"].ok is True


def test_one_freshness_check_for_a_printed_list(tmp_path):
    """The decision board and the chief of staff's gate both ask: is this printed list the ledger's? One answer."""
    import pytest
    import ledger_project_org as P
    space, _ = printed_space(tmp_path)
    root = P.list_revision(space)
    assert root
    L.Ledger(space, "gregor@mac").add("Added after the print", state="NEXT")
    with pytest.raises(ValueError):
        P.list_revision(space)
    P.project_space(space)
    assert P.list_revision(space) != root


def test_cadence_runs_in_a_switched_space_are_read_from_its_log(tmp_path):
    import cadence_liveness as C
    space = tmp_path / "6-meridian"
    switch(space)
    L.Log(space, "miles@dayshift").write("metric.attest", {"metric": "cadence.run", "duty": "risk-review", "ok": True})
    L.Log(space, "winston@box").write("metric.attest", {"metric": "cadence.run", "duty": "other"})
    runs = C._attests(space, "miles", "cadence.run")
    assert [p["duty"] for _, p in runs] == ["risk-review"]


def test_autofix_escalates_a_given_up_repair_until_the_job_recovers(tmp_path, monkeypatch):
    import jobs.autofix as A
    switch(tmp_path)
    monkeypatch.setattr(A, "_space", lambda root: tmp_path)
    monkeypatch.setattr(A, "_acked", lambda: set())
    led = L.Ledger(tmp_path, "mac@mac")
    tid, _ = led.ensure("Repair nightly-x", key="autofix:nightly-x:fp1", assignee="miles", job="nightly-x")
    L.Ledger(tmp_path, "miles@dayshift").set(tid, state="WAITING", waiting_for="a person: the check failed 3 times (y)")
    reps = A.repairs(tmp_path)
    assert [(r["id"], r["status"], r["closed_kind"]) for r in reps] == [(tid, "dismissed", "dropped")]
    assert any("gave up" in e for e in A.escalations(tmp_path))
    L.Log(tmp_path, "miles@dayshift").write("metric.attest", {"metric": "job.verify", "job": "nightly-x",
                                                              "ok": True, "failures": []})
    assert A.escalations(tmp_path) == []


def test_job_verify_closes_a_passing_jobs_task_in_a_switched_space(tmp_path, monkeypatch):
    import job_verify as V
    switch(tmp_path)
    (tmp_path / "org").mkdir(exist_ok=True)
    (tmp_path / "org" / "next_actions.org").write_text("")
    monkeypatch.setattr(V, "TASK_FILE", str(tmp_path / "org" / "next_actions.org"))
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    t = L.Ledger(tmp_path, "gregor@mac").add("Make nightly-x pass", state="NEXT")
    assert V._close_through_ledger(t) is True
    assert L.state_of(tmp_path)[0][t]["state"] == "DONE"


def test_the_unpublished_queue_reads_a_switched_spaces_own_ledger(tmp_path):
    import ledger_queue as Q
    space, origin, g = bare_and_clone(tmp_path)
    L.Ledger(space, "mac@mac").add("Pushed already", state="NEXT")
    L.cycle(space, writer="mac@mac")
    L.Ledger(space, "mac@mac").add("Not pushed yet", state="NEXT")
    assert [i["title"] for i in Q.unpublished_creates(space)] == ["Not pushed yet"]


def test_release_subscribers_never_fail_on_a_switched_space(tmp_path, monkeypatch):
    """Owner-request release alerts in a switched space come back with the watcher's request reports (follow-up);
    until then the subscriber reads no frozen old events there."""
    import ledger.log
    import ledger_subscribers as S
    switch(tmp_path)
    monkeypatch.setattr(ledger.log, "read_task_events", lambda space: ["a frozen old release"])
    assert list(S._read_task_events(tmp_path)) == []


def test_a_sync_conflict_in_a_switched_space_files_one_task_under_its_key(tmp_path, monkeypatch):
    import ledger_transport as T
    import roster
    switch(tmp_path)
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    monkeypatch.setattr(roster, "owner", lambda: "gregor")
    k = {"path": "org/inbox.org", "ours": "aaa111", "theirs": "bbb222", "merge": "ccc333", "how": "union"}
    first = T.file_conflict_tasks(tmp_path, [dict(k)])
    again = T.file_conflict_tasks(tmp_path, [dict(k)])
    st = L.state_of(tmp_path)[0]
    assert first == again and first[0] in st
    t = st[first[0]]
    assert t["title"].startswith("Resolve the sync conflict") and t["assignee"] == "gregor" and t.get("deadline")
    assert not (tmp_path / ".datacore" / "events").exists()


def test_the_git_relay_holds_back_a_broken_or_rewritten_task_ledger(tmp_path):
    import git_relay as G
    space, origin, g = bare_and_clone(tmp_path)
    led = L.Ledger(space, "mac@mac")
    led.add("One", state="NEXT")
    led.add("Two", state="NEXT")
    L.cycle(space, writer="mac@mac")
    base = g("rev-parse", "HEAD").stdout.strip()
    assert G.ledger_forks(space) == [] and G.publication_forks(space, base, base) == []
    path = space / L.DIR / "mac@mac.jsonl"
    path.write_text(path.read_text().replace('"One"', '"Changed"'))  # a rewritten line
    assert G.ledger_forks(space)
    g("add", "--", str(path))
    g("commit", "-q", "-m", "rewrite")
    assert G.publication_forks(space, g("rev-parse", "HEAD").stdout.strip(), base)


def test_hermes_files_a_delegation_into_a_switched_space_through_the_door(tmp_path, monkeypatch):
    import hermes_plugin as H
    import delegation_watch
    space = tmp_path / "2-datacore"
    switch(space)
    (space / ".datacore" / "config.yaml").write_text("{}\n")
    (space / "org").mkdir()
    monkeypatch.setattr(H, "identity", lambda refresh=False: {"ok": True, "actor": "tris"})
    monkeypatch.setattr(H, "_lib", lambda: True)
    monkeypatch.setattr(H, "_root", lambda: tmp_path)
    monkeypatch.setattr(H, "_publish_soon", lambda space_dir: None)
    monkeypatch.setattr(delegation_watch, "listening_problem", lambda *a, **k: None)
    out = H.delegate_handler(space="2-datacore", title="Write the weekly note", assignee="miles",
                             done_when="the weekly note exists", check="test -s 0-inbox/weekly-note.md && grep -qi 'open decisions' 0-inbox/weekly-note.md && test $(grep -c '^- ' 0-inbox/weekly-note.md) -ge 3")
    assert out.startswith("appended"), out
    (t,) = [t for t in L.state_of(space)[0].values()]
    assert t["title"] == "Write the weekly note" and t["assignee"] == "miles" and t["created_by"].startswith("tris@")
    assert not (space / ".datacore" / "events").exists()


def test_github_reconcile_closes_a_switched_task_through_the_door_not_the_printed_file(tmp_path, monkeypatch):
    import gh_reconcile as G
    space, t = printed_space(tmp_path)
    (space / "org" / "inbox.org").write_text("")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    monkeypatch.setattr(G.subprocess, "run", lambda *a, **k: type("P", (), {"returncode": 0, "stderr": "", "stdout": ""})())
    monkeypatch.setattr(G, "load_config", lambda d: ({}, {}))
    monkeypatch.setattr(G, "build_output_index", lambda d: {})
    monkeypatch.setattr(G, "for_space", lambda cfg, s: None)
    monkeypatch.setattr(G, "git_pull_ff", lambda s: None)
    commits = []
    monkeypatch.setattr(G, "git_commit_push", lambda s, files, msg: commits.append(files) or True)

    def close_first(org_file, *a, **k):  # stands in for "its pull request was merged"
        text = Path(org_file).read_text()
        if "* NEXT Existing task" not in text:
            return 0
        Path(org_file).write_text(text.replace("* NEXT Existing task", "* DONE Existing task", 1))
        return 1
    monkeypatch.setattr(G, "reconcile_file", close_first)
    printed_before = (space / "org" / "next_actions.org").read_text()
    assert G.reconcile_all(tmp_path, dry_run=False) == 1
    assert L.state_of(space)[0][t]["state"] == "DONE"
    assert not any(str(f).endswith("next_actions.org") for files in commits for f in files)
    assert (space / "org" / "next_actions.org").read_text() != printed_before  # printed again by the ledger


def test_owner_requests_in_a_switched_space_are_counted_and_reported(tmp_path):
    import delegation_watch as W
    space = tmp_path / "2-datacore"
    switch(space)
    tris, miles = L.Ledger(space, "tris@hermes"), L.Ledger(space, "miles@dayshift")
    a = tris.add("Owner asked: draft the note", state="TODO", assignee="miles", asked_by="gregor")
    b = tris.add("Owner asked: check the books", state="TODO", assignee="miles", asked_by="gregor")
    miles.claim(a)
    miles.set(b, state="REVIEW")
    tris.add("Not an owner request", state="TODO", assignee="miles")
    folded = W.states(tmp_path)[0]
    assert W.requests_line(folded) == "Your requests: 1 open, 1 finished (each finished one was reported to you)."
    views = {iid: it for _, iid, it in W._requests(folded)}
    assert views[a].status == "claimed" and views[b].status == "completed"


def test_the_watchers_refresh_syncs_a_switched_space_with_the_task_ledger(tmp_path, monkeypatch):
    import delegation_watch as W
    space, origin, g = bare_and_clone(tmp_path)
    L.Ledger(space, "tris@hermes").add("Owner asked", state="TODO", assignee="miles", asked_by="gregor")
    assert W._converge(space) is True
    published = subprocess.run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=origin, capture_output=True, text=True).stdout
    assert "ledger/tris@hermes.jsonl" in published


# --- switching back: every change made while switched reaches the old ledger -----------------------

def test_switching_back_carries_every_change_made_while_switched(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_ACTOR", "mac")  # the old writer refuses an undeclared host
    import taskledger_migrate as M
    import taskledger_switch_back as SB
    from ledger.fold import fold, org_task_state
    from ledger.log import EventLog, read_task_events
    space = tmp_path / "2-sp"
    keys = {"keys_dir": tmp_path / "keys", "registry_path": tmp_path / "registry.yaml"}
    old = EventLog(space, "mac", **keys)
    old.append("item.create", {"id": "a1", "title": "Keep me", "state": "TODO"})
    old.append("item.create", {"id": "b1", "title": "Close me", "state": "NEXT"})
    old.append("item.create", {"id": "d1", "title": "Reopen me", "state": "NEXT"})
    old.append("item.dismiss", {"id": "d1", "kind": "dropped", "reason": "not now"})
    rows = M.creates(list(fold(read_task_events(space)).items.values()), org_task_state, "migration@mac")
    (space / L.DIR).mkdir()
    (space / L.DIR / "migration@mac.jsonl").write_text("".join(L.dump(r) + "\n" for r in rows))
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    new = L.Ledger(space, "mac@mac")
    new.set("a1", title="Kept, renamed", scheduled="2026-12-08", properties={"DONE_WHEN": "a check"})
    new.set("b1", state="DONE")
    new.set("d1", state="NEXT", reopen=True)
    c = new.add("Added while switched", state="NEXT", tags=["AI"])
    assert len(SB.plan(space)) >= 4
    result = SB.apply(space, "mac", **keys)
    assert result["differences"] == [] and (space / ".datacore" / "ledger-phase").read_text().strip() == "1"
    items = fold(read_task_events(space)).items
    assert items["a1"].title == "Kept, renamed" and org_task_state(items["b1"]) == "DONE"
    assert org_task_state(items["d1"]) == "NEXT" and c in items


def test_a_folder_that_is_not_a_git_repository_is_never_synced_and_nothing_is_moved(tmp_path):
    """Found by the reviewed runner's trial: sync set a writer's file aside in a non-git folder, then failed."""
    L.Ledger(tmp_path, "gregor@mac").add("Stays where it is", state="NEXT")
    out = L.cycle(tmp_path, writer="miles@mac")
    assert out["refused"] and out["synced"] == []
    r = L.sync(tmp_path, "miles@mac")
    assert r["problems"] and not (tmp_path / "ledger-refused").exists()
    assert "Stays where it is" in (tmp_path / L.DIR / "gregor@mac.jsonl").read_text()


# --- found by the phase E review (6 December 2026), each written before its fix ---------------------

def _adds(repo, n, start):
    import taskledger as T
    led = T.Ledger(repo, "mac@mac")
    for i in range(n):
        led.add(f"task {start + i}", state="NEXT")


def _logs(repo, n, start):
    import taskledger as T
    log = T.Log(repo, "mac@mac")
    for i in range(n):
        log.write("note", {"i": start + i})


def test_concurrent_writes_by_one_writer_never_corrupt_its_file(tmp_path):
    """B1: four processes writing as one writer at once left 0 of 80 tasks readable."""
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    for target in (_adds, _logs):
        procs = [ctx.Process(target=target, args=(str(tmp_path), 20, k * 100)) for k in range(4)]
        [p.start() for p in procs]
        [p.join() for p in procs]
    assert len(L.state_of(tmp_path)[0]) == 80 and L.check(tmp_path) == []
    assert len(list(L.log_entries(tmp_path))) == 80


def _funnel_space(tmp_path):
    import ledger_project_org as P
    space = tmp_path / "2-sp"
    switch(space)
    t = L.Ledger(space, "gregor@mac").add("A task", state="NEXT", tags=["AI"], assignee="miles",
                                          plan="line one\nline two", approved_by="gregor",
                                          body="First line of the body.\nSecond line.",
                                          properties={"DONE_WHEN": "a check"})
    P.project_space(space)
    return space, t, str(space / "org" / "next_actions.org")


def test_the_funnel_maps_a_mirrored_property_back_to_its_field(tmp_path):
    """B2: reassigning through the tool wrote properties.ASSIGNEE; the runner kept reading assignee."""
    space, t, org = _funnel_space(tmp_path)
    tool("update", "--file", org, "--id", t, "--property", "ASSIGNEE=tris")
    s = L.state_of(space)[0][t]
    assert s["assignee"] == "tris" and "ASSIGNEE" not in (s.get("properties") or {})


def test_the_funnel_changes_only_what_the_edit_changed(tmp_path):
    """B2/B6: an unrelated edit re-sent approved_by, turned the multi-line plan into '|' and re-indented the body."""
    space, t, org = _funnel_space(tmp_path)
    before = L.state_of(space)[0][t]
    tool("update", "--file", org, "--id", t, "--property", "DONE_WHEN=a better check")
    after = L.state_of(space)[0][t]
    assert after["properties"] == {"DONE_WHEN": "a better check"}
    assert after["plan"] == before["plan"] and after["body"] == before["body"]
    (last,) = [e for e in L.load(space)[0] if e["writer"] == "mac@mac"]
    assert set(last["data"]) == {"properties"}


def test_a_task_the_tool_adds_keeps_its_assignee(tmp_path):
    """B3: the create payload (assignee, requested_by) was dropped."""
    space, _, org = _funnel_space(tmp_path)
    out = tool("add", "--allow-any-file", "--file", org, "--heading", "Delegated", "--state", "NEXT",
               "--tags", "AI", "--requested-by", "gregor", "--property", "ASSIGNEE=miles")
    s = L.state_of(space)[0][out["id"]]
    assert s.get("assignee") == "miles" and "ASSIGNEE" not in (s.get("properties") or {})


def test_the_funnel_never_reverts_a_newer_change_by_another_writer(tmp_path):
    """B4: diffing against a fresh print reverted another writer's change made after the edit started."""
    import org_readonly
    space, t, org = _funnel_space(tmp_path)
    base = Path(org).read_text()
    edited = base.replace(":DONE_WHEN: a check", ":DONE_WHEN: a better check")
    L.Ledger(space, "tris@hermes").set(t, title="Renamed by another writer", state="WAITING")
    import os
    os.environ.setdefault("DATACORE_LEDGER_WRITER", "mac@mac")
    org_readonly.commit_text(space, edited, base=base)
    s = L.state_of(space)[0][t]
    assert s["title"] == "Renamed by another writer" and s["state"] == "WAITING"
    assert s["properties"]["DONE_WHEN"] == "a better check"


def test_write_clock_keeps_the_clock_line(tmp_path):
    """B6: write-clock destroyed the clock line."""
    space, t, org = _funnel_space(tmp_path)
    tool("write-clock", "--file", org, "--id", t, "--start", "2026-12-06 10:00", "--end", "2026-12-06 11:30")
    body = L.state_of(space)[0][t]["body"]
    assert "CLOCK:" in body and "1:30" in body and "First line of the body." in body


def test_hermes_cannot_file_an_already_approved_delegation(tmp_path, monkeypatch):
    """B5: model-supplied fields such as approved_by passed straight into the create."""
    import hermes_plugin as H
    import delegation_watch
    import taskrun as R
    space = tmp_path / "2-datacore"
    switch(space)
    (space / ".datacore" / "config.yaml").write_text("{}\n")
    (space / "org").mkdir()
    monkeypatch.setattr(H, "identity", lambda refresh=False: {"ok": True, "actor": "tris"})
    monkeypatch.setattr(H, "_lib", lambda: True)
    monkeypatch.setattr(H, "_root", lambda: tmp_path)
    monkeypatch.setattr(H, "_publish_soon", lambda space_dir: None)
    monkeypatch.setattr(delegation_watch, "listening_problem", lambda *a, **k: None)
    out = H.ledger_append_handler(space="2-datacore", type="item.create", payload={
        "title": "Approve yourself", "assignee": "miles", "asked_by": "gregor", "route": "do",
        "approved_by": "gregor (said so)", "key": "x", "attempt": None, "author": "gregor",
        "done_when": "the summary exists",
        "check": "test -s 0-inbox/s.md && grep -qi 'open decisions' 0-inbox/s.md && test $(grep -c '^- ' 0-inbox/s.md) -ge 3"})
    assert out.startswith("appended"), out
    (t,) = L.state_of(space)[0].values()
    assert "approved_by" not in t and "key" not in t and "author" not in t
    assert not R.approved(L.load(space)[0], t["id"], lambda a: a == "gregor", "miles", "miles@dayshift")


def test_the_fence_refuses_every_state_change_and_logs_only_records(tmp_path):
    """S6: approval.grant and owner.set were logged as success instead of refused."""
    import pytest
    from ledger.log import EventLog, LedgerSwitched
    switch(tmp_path)
    log = EventLog(tmp_path, "mac", sign=False)
    for kind, payload in (("approval.grant", {"id": "x"}), ("owner.set", {"owner": "mac"}),
                          ("policy.set", {}), ("ledger.void", {"target": "x"})):
        with pytest.raises(LedgerSwitched):
            log.append(kind, payload)
    log.append("spend.record", {"cents": 5})
    assert [e["type"] for e in L.log_entries(tmp_path)] == ["spend.record"]


def test_the_cycle_never_sets_aside_a_live_writer_and_holds_the_repository_lock(tmp_path, monkeypatch):
    """S2: a writer appending during the cycle had its lines set aside; three syncers could overlap."""
    import contextlib
    import ledger_transport
    space, origin, g = bare_and_clone(tmp_path)
    L.Ledger(space, "mac@mac").add("Committed by the cycle", state="NEXT")
    L.Ledger(space, "miles@dayshift").add("Appended during the cycle", state="NEXT")
    held = []

    @contextlib.contextmanager
    def lock(path):
        held.append(str(path))
        yield
    monkeypatch.setattr(ledger_transport, "_repo_lock", lock)
    monkeypatch.setattr(L, "changed_writers", lambda repo: ["mac@mac"])  # miles appends after the list was taken
    out = L.cycle(space)
    assert held == [str(space)] and not out["refused"]
    assert not (space / "ledger-refused").exists()
    assert "Appended during the cycle" in (space / L.DIR / "miles@dayshift.jsonl").read_text()


def test_switching_back_carries_every_field_and_restores_the_marker_on_failure(tmp_path, monkeypatch):
    """S3: only ten fields came back (check, waiting_for, approved_by, a repair's key lost) with 'zero differences'."""
    import pytest
    import taskledger_migrate as M
    import taskledger_switch_back as SB
    from ledger.fold import fold, org_task_state
    from ledger.log import EventLog, read_task_events
    monkeypatch.setenv("DATACORE_ACTOR", "mac")
    space = tmp_path / "2-sp"
    keys = {"keys_dir": tmp_path / "keys", "registry_path": tmp_path / "registry.yaml"}
    EventLog(space, "mac", **keys).append("item.create", {"id": "a1", "title": "Keep me", "state": "TODO"})
    rows = M.creates(list(fold(read_task_events(space)).items.values()), org_task_state, "migration@mac")
    (space / L.DIR).mkdir()
    (space / L.DIR / "migration@mac.jsonl").write_text("".join(L.dump(r) + "\n" for r in rows))
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    led = L.Ledger(space, "mac@mac")
    led.set("a1", state="WAITING", waiting_for="the owner", check="test -s x", approved_by="gregor")
    rid, _ = led.ensure("Repair: x", key="repair:x", assignee="miles", check="! grep -q x f")
    real_append = EventLog.append
    monkeypatch.setattr(EventLog, "append", lambda self, *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        SB.apply(space, "mac", **keys)
    assert (space / ".datacore" / "ledger-phase").read_text().strip() == "taskledger"
    monkeypatch.setattr(EventLog, "append", real_append)
    assert SB.apply(space, "mac", **keys)["differences"] == []
    items = fold(read_task_events(space)).items
    a, r = items["a1"].payload, items[rid].payload
    assert (a.get("waiting_for"), a.get("check"), a.get("approved_by")) == ("the owner", "test -s x", "gregor")
    assert (r.get("key"), r.get("check"), r.get("assignee")) == ("repair:x", "! grep -q x f", "miles")


def test_a_capture_moves_from_the_inbox_into_a_switched_list(tmp_path):
    """S1: moving a task from the inbox to the task list failed in a switched space."""
    space, _, org = _funnel_space(tmp_path)
    inbox = space / "org" / "inbox.org"
    inbox.write_text("#+TITLE: Inbox\n\n* TODO Call the accountant  :admin:\n  :PROPERTIES:\n  :ID: cap-1\n"
                     "  :ASSIGNEE: gregor\n  :DONE_WHEN: the call happened\n  :END:\n  Ask about the filing date.\n")
    out = tool("move", "--from", str(inbox), "--to", org, "--id", "cap-1")
    assert out.get("moved") and out.get("admitted"), out
    t = L.state_of(space)[0]["cap-1"]
    assert (t["title"], t["state"], t.get("assignee")) == ("Call the accountant", "TODO", "gregor")
    assert t["properties"] == {"DONE_WHEN": "the call happened"} and t["body"] == "Ask about the filing date."
    assert "cap-1" not in inbox.read_text() and "Call the accountant" in Path(org).read_text()


def test_a_conflict_task_in_a_switched_space_keeps_its_conflict_id_so_it_alerts_once(tmp_path, monkeypatch):
    """S5: the conflict task got a generated id, so the alert marker (keyed by conflict id) never stuck."""
    import ledger_transport as T
    import roster
    switch(tmp_path)
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    monkeypatch.setattr(roster, "owner", lambda: "gregor")
    k = {"path": "org/inbox.org", "ours": "aaa111", "theirs": "bbb222", "merge": "ccc333", "how": "union"}
    (tid,) = T.file_conflict_tasks(tmp_path, [dict(k)])
    assert tid == T._conflict_item_id(tmp_path, k) and T._alerted_marker(tid) is not None


def test_job_verify_says_so_when_the_ledger_ignored_its_close(tmp_path, monkeypatch):
    """S9: DONE on a task this writer worked on is ignored by the ledger; job_verify still reported it closed."""
    import job_verify as V
    switch(tmp_path)
    (tmp_path / "org").mkdir(exist_ok=True)
    (tmp_path / "org" / "next_actions.org").write_text("")
    monkeypatch.setattr(V, "TASK_FILE", str(tmp_path / "org" / "next_actions.org"))
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    t = L.Ledger(tmp_path, "gregor@mac").add("Make nightly-x pass", state="NEXT")
    L.Ledger(tmp_path, "mac@mac").claim(t)  # this host worked on it: its own DONE does not count
    assert V._close_through_ledger(t) is False
    assert L.state_of(tmp_path)[0][t]["state"] != "DONE"


def test_the_delegation_canary_runs_in_a_switched_space(tmp_path, monkeypatch):
    """S7: the canary read and wrote the old ledger, so it would fail every day in a switched space."""
    import argparse
    import delegation_canary as C
    space, origin, g = bare_and_clone(tmp_path)
    monkeypatch.setattr(C, "RESULT", tmp_path / "canary.json")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "winston@box")
    args = argparse.Namespace(space=space, assignee="miles", max_age_hours=26)
    assert C.cmd_run(args) == 0
    iid = json.loads((tmp_path / "canary.json").read_text())["item"]
    t = L.state_of(space)[0][iid]
    assert t["assignee"] == "miles" and t["check"].startswith("test -f") and not (space / ".datacore" / "events").exists()
    L.Ledger(space, "miles@dayshift").set(iid, state="REVIEW")
    assert C.cmd_check(args) == 0 and json.loads((tmp_path / "canary.json").read_text())["verdict"] == "completed"


def test_autofix_says_a_declined_repair_is_declined_not_open(tmp_path, monkeypatch):
    """S8: a repair the owner cancelled was reported as 'still open'."""
    import types
    import jobs.autofix as A
    switch(tmp_path)
    monkeypatch.setattr(A, "_space", lambda root: tmp_path)
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    led = L.Ledger(tmp_path, "mac@mac")
    tid, _ = led.ensure("Repair x", key="autofix:x:fp1", assignee="miles")
    L.Ledger(tmp_path, "gregor@mac").set(tid, state="CANCELLED")
    tid2, added = led.ensure("Repair x", key="autofix:x:fp1", assignee="miles")
    assert (tid2, added) == (tid, False)
    import inspect
    assert "declined" in inspect.getsource(A.delegate)


def test_the_cycle_reports_an_older_host_writing_the_old_ledger_after_the_switch(tmp_path):
    """S4: the marker reaches every host by git; a host on an older core keeps writing .datacore/events silently."""
    space, origin, g = bare_and_clone(tmp_path)
    assert L.cycle(space, writer="mac@mac")["problems"] == []
    (space / ".datacore" / "events").mkdir(parents=True, exist_ok=True)
    (space / ".datacore" / "events" / "box.jsonl").write_text('{"type": "item.create"}\n')
    g("add", ".datacore/events")
    g("commit", "-q", "-m", "ledger: autosave (an older host)")
    out = L.cycle(space, writer="mac@mac")
    # a warning, reported once: as a problem it would stop the print and the overnight run every hour, for good,
    # since the commit stays in history (verification after a2beb95a)
    assert any("old ledger" in w for w in out["warnings"]) and out["problems"] == [], out
    again = L.cycle(space, writer="mac@mac")
    assert again["warnings"] == [] and again["problems"] == [], again
    # seen by everyone, not only by whichever cycle ran first: one entry in the space's own log (verification)
    found = [e for e in L.log_entries(space) if e["type"] == "warning"]
    assert len(found) == 1 and "old ledger" in found[0]["data"]["text"], found


def test_github_reconcile_keeps_a_change_printed_while_it_talked_to_github(tmp_path, monkeypatch):
    """Review B4 (verification): the base is the text the scratch copy was taken from, not the print as it stands
    after the GitHub calls; otherwise a change printed in that window is reverted."""
    import gh_reconcile as G
    import ledger_project_org as P
    space, t = printed_space(tmp_path)
    other = L.Ledger(space, "gregor@mac").add("Other task", state="NEXT")
    P.project_space(space)
    (space / "org" / "inbox.org").write_text("")
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "mac@mac")
    monkeypatch.setattr(G.subprocess, "run", lambda *a, **k: type("P", (), {"returncode": 0, "stderr": "", "stdout": ""})())
    monkeypatch.setattr(G, "load_config", lambda d: ({}, {}))
    monkeypatch.setattr(G, "build_output_index", lambda d: {})
    monkeypatch.setattr(G, "for_space", lambda cfg, s: None)
    monkeypatch.setattr(G, "git_pull_ff", lambda s: None)
    monkeypatch.setattr(G, "git_commit_push", lambda s, files, msg: True)

    def close_first(org_file, *a, **k):
        text = Path(org_file).read_text()
        if "* NEXT Existing task" not in text:
            return 0
        L.Ledger(space, "tris@hermes").set(other, state="WAITING")  # meanwhile, someone else's change is printed
        P.project_space(space)
        Path(org_file).write_text(text.replace("* NEXT Existing task", "* DONE Existing task", 1))
        return 1
    monkeypatch.setattr(G, "reconcile_file", close_first)
    assert G.reconcile_all(tmp_path, dry_run=False) == 1
    s = L.state_of(space)[0]
    assert s[t]["state"] == "DONE" and s[other]["state"] == "WAITING", (s[t]["state"], s[other]["state"])


def test_a_moved_capture_keeps_its_subtasks_and_the_parent_it_is_given(tmp_path):
    """S1 (verification): the capture's subtasks left the inbox and reached nothing, and --parent-id was ignored."""
    space, _, org = _funnel_space(tmp_path)
    home = L.Ledger(space, "gregor@mac").add("The admin project", state="NEXT")
    inbox = space / "org" / "inbox.org"
    inbox.write_text("#+TITLE: Inbox\n\n* TODO Prepare the filing\n  :PROPERTIES:\n  :ID: cap-2\n  :END:\n"
                     "** TODO Collect the receipts\n   :PROPERTIES:\n   :ID: sub-1\n   :END:\n"
                     "** TODO Ask about the date\n")
    out = tool("move", "--from", str(inbox), "--to", org, "--id", "cap-2", "--parent-id", home)
    assert out.get("moved"), out
    s = L.state_of(space)[0]
    assert s["cap-2"].get("parent") == home
    subs = sorted(t["title"] for t in s.values() if t.get("parent") == "cap-2")
    assert subs == ["Ask about the date", "Collect the receipts"], subs
    assert "Prepare the filing" not in inbox.read_text()


def test_the_health_check_shows_an_old_ledger_warning_for_a_week(tmp_path):
    """Verification after 473d134f: the S4 warning reached a log overwritten the next hour; the health check reads
    the space's own log, and the space stays ok (a warning stops nothing)."""
    import ledger_health as H
    space = tmp_path / "2-datacore"
    switch(space)
    (space / ".datacore" / "config.yaml").write_text("{}\n")
    L.Ledger(space, "gregor@mac").add("A task", state="NEXT")
    L.Log(space, "box@box").write("warning", {"text": "the old ledger was written after the switch: abc123"})
    rows = []
    r = H.check(tmp_path, per_space=rows)
    assert r["ok"] is True and rows == [("2-datacore", "ok; 1 warning this week: the old ledger was written after "
                                                       "the switch: abc123")], rows


def test_the_cycle_command_uses_the_writer_it_is_given(tmp_path, monkeypatch):
    """Verification after 473d134f: `taskledger.py cycle` ignored --writer."""
    space, origin, g = bare_and_clone(tmp_path)
    seen = []
    monkeypatch.setattr(L, "cycle", lambda repo, online=True, writer=None: seen.append(writer) or
                        {"synced": [], "refused": "", "problems": [], "warnings": []})
    assert L.main(["--space", str(space), "--writer", "mac@mac", "cycle"]) == 0 and seen == ["mac@mac"]


def test_a_merge_refused_for_another_writers_uncommitted_file_is_reported_not_a_crash(tmp_path):
    """6 December (plur space): git refused the cycle's merge because another writer's uncommitted file would be
    overwritten; there was no conflict to resolve, the resolver committed nothing and the cycle crashed."""
    space, origin, g = bare_and_clone(tmp_path)
    (space / "org").mkdir(exist_ok=True)
    (space / "org" / "inbox.org").write_text("* TODO one\n")
    g("add", "org/inbox.org"); g("commit", "-q", "-m", "inbox"); g("push", "-q", "origin", "main")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, capture_output=True)
    (other / "org" / "inbox.org").write_text("* TODO one\n* TODO two\n")
    for a in (["-c", "user.email=o@o", "-c", "user.name=o", "commit", "-qam", "upstream edit"], ["push", "-q"]):
        subprocess.run(["git", *a], cwd=other, check=True, capture_output=True)
    (space / "org" / "inbox.org").write_text("* TODO one\n* TODO local, uncommitted\n")
    L.Ledger(space, "mac@mac").add("A task", state="NEXT")
    out = L.cycle(space, writer="mac@mac")
    assert "inbox.org" in (out["refused"] + " ".join(out["problems"])), out
    assert (space / "org" / "inbox.org").read_text() == "* TODO one\n* TODO local, uncommitted\n"


def test_a_hand_edit_to_a_switched_list_reaches_the_ledger_before_the_next_print(tmp_path, monkeypatch):
    """6 December: the chief of staff's inbox job routes captures by editing next_actions.org by hand. In a switched
    space the next print erased them (the old ledger read hand edits back; the task ledger did not). The print now
    takes the difference from its own last print through the one door, and never reverts another writer's change."""
    import subprocess as sp
    import ledger_project_org as P
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "winston@box")
    space, t = printed_space(tmp_path)
    sp.run(["git", "init", "-q", str(space)], check=True, capture_output=True)
    other = L.Ledger(space, "gregor@mac").add("Other task", state="NEXT")
    P.project_space(space)  # the print this machine last wrote
    L.Ledger(space, "tris@hermes").set(other, state="WAITING")  # another writer, after that print
    org = space / "org" / "next_actions.org"
    text = org.read_text().replace("* NEXT Existing task", "* DONE Existing task", 1)
    org.write_text(text.rstrip("\n") + "\n* TODO Routed capture by hand\n")
    P.project_space(space)
    s = L.state_of(space)[0]
    assert s[t]["state"] == "DONE"
    assert any(x["title"] == "Routed capture by hand" for x in s.values())
    assert s[other]["state"] == "WAITING"
    assert "Routed capture by hand" in org.read_text()
