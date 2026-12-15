"""The Mac's join, rebuilt small (fat-loss, 15 December 2026; spec in 2-datacore/2-projects/join-poc/SPEC.md).
Written before the code; each test names the spec line or the owner's decision it carries.

Real git repositories in a temporary Data root, each with a local bare remote whose upload-pack and receive-pack are
traps: any fetch, pull, push or ls-remote leaves a file behind (invariant 3)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import visitor_join as vj
from jobs import awake

NOW = 1_800_000_000.0


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def data(tmp_path, monkeypatch):
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "t")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "t@example.invalid")
    root, called = tmp_path / "Data", tmp_path / "remote-was-called"
    root.mkdir()
    traps = {}
    for side in ("upload-pack", "receive-pack"):
        t = tmp_path / f"trap-{side}"
        t.write_text(f'#!/bin/sh\ntouch "{called}"\nexec git {side} "$@"\n')
        t.chmod(0o755)
        traps[side] = t

    def space(name, files=None):
        origin = tmp_path / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        d = root / name
        subprocess.run(["git", "clone", "-q", str(origin), str(d)], check=True, capture_output=True)
        git(d, "checkout", "-q", "-b", "main")
        for rel, text in (files or {"README.md": "hi\n"}).items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text)
        git(d, "add", "-A")
        git(d, "commit", "-q", "-m", "seed")
        git(d, "push", "-q", "origin", "main")
        git(d, "config", "remote.origin.uploadpack", str(traps["upload-pack"]))
        git(d, "config", "remote.origin.receivepack", str(traps["receive-pack"]))
        return d

    monkeypatch.setattr(vj, "ROOT", root)
    for attr, name in (("RECORD", "join.json"), ("ATTEMPT", "join-attempt.json"), ("LOG", "join.log"),
                       ("DUTIES", "join-duties.json")):
        monkeypatch.setattr(vj, attr, tmp_path / name)
    monkeypatch.setattr(vj, "STATE", tmp_path)
    monkeypatch.setattr(awake, "in_dark_wake", lambda **kw: False)
    return {"root": root, "space": space, "called": called, "tmp": tmp_path}


# --- measure: git only, never the network; the new ledger's files are ordinary files ----------------------------

def test_measure_counts_what_is_only_here_without_the_old_ledger(data):
    """SPEC: measure reads git only; every space with a git folder (no .datacore/events gate)."""
    s = data["space"]("2-x")
    (s / "journal.md").write_text("new\n")                 # one uncommitted file
    (s / "a.md").write_text("a\n")
    git(s, "add", "a.md")
    git(s, "commit", "-q", "-m", "one unpushed commit")
    m = vj.measure()
    assert (m["ahead"], m["gap"]) == (2, 1), m             # ahead: 1 file + 1 commit; gap: the commit
    assert m["blocked"] == ["2-x: 1 commit on main not on its remote"]
    assert not data["called"].exists(), "measure contacted a remote"


def test_measure_reports_what_the_last_fetch_brought_and_is_not_merged(data):
    s = data["space"]("2-x")
    other = data["tmp"] / "other"
    subprocess.run(["git", "clone", "-q", str(data["tmp"] / "2-x.git"), str(other)], check=True, capture_output=True)
    (other / "b.md").write_text("b\n")
    git(other, "add", "b.md")
    git(other, "commit", "-q", "-m", "elsewhere")
    git(other, "push", "-q", "origin", "main")
    git(s, "fetch", "-q", "origin")  # the cycle's fetch, earlier: it springs the trap, so the trap is reset
    data["called"].unlink()
    assert vj.measure()["behind"] == 1
    assert not data["called"].exists()


def test_a_side_branch_is_not_unpublished_work_on_main(data):
    """The one door treats a person's own branch as a note (owner, 6 December 2026), not a failure."""
    s = data["space"]("2-x")
    git(s, "checkout", "-q", "-b", "side")
    (s / "c.md").write_text("c\n")
    git(s, "add", "c.md")
    git(s, "commit", "-q", "-m", "on a side branch")
    assert vj.measure()["gap"] == 0


def test_measure_leaves_out_a_space_synced_by_hand(data):
    """SPEC decided 8."""
    s = data["space"]("10-y", {".datacore/sync-phase": "manual\n"})
    (s / "x.md").write_text("x\n")
    assert vj.measure()["ahead"] == 0


def test_measure_leaves_out_links_and_folders_without_git(data):
    s = data["space"]("2-x")
    (data["root"] / "4-alias").symlink_to(s)
    (data["root"] / "5-plain").mkdir()
    (s / "x.md").write_text("x\n")
    assert vj.measure()["ahead"] == 1


# --- the verdict and the failed spaces come from the cycle itself ------------------------------------------------

def _cycle(monkeypatch, rc, out):
    monkeypatch.setattr(vj, "converge", lambda: (rc, out))


def test_failed_spaces_are_read_from_the_cycles_own_output(data, monkeypatch):
    """SPEC decided 5, with the line shapes ledger_phase1_cycle.sh prints today."""
    out = ("=== 2026-12-15 17:01Z phase-1 cycle ===\n"
           "sync 10-nowva: FAILED (task ledger): {...} (see x.log)\n"
           "converge 3-z: FAILED: refused (skipping this space; see y.log)\n"
           "sync failed for: 10-nowva 3-z - the other spaces ran\n")
    assert vj.failed_spaces(out) == ["10-nowva", "3-z"]
    assert vj.failed_spaces("ingest FAILED without naming a space: boom\n") == []


def test_the_dead_ingest_log_is_never_read(data, monkeypatch):
    """phase1-ingest.log has not been written since 6 December; its old FAILED lines must not make a failed cycle
    look partial."""
    (data["tmp"] / "phase1-ingest.log").write_text("9-practice     FAILED: old\n2-datacore     ok\n")
    _cycle(monkeypatch, 1, "=== cycle ===\nsomething broke before any space ran\n")
    ran = []
    monkeypatch.setattr(vj, "duties", lambda triggers, **kw: ["a-duty"])
    monkeypatch.setattr(vj, "checkers", lambda **kw: [])
    monkeypatch.setattr(vj, "gates", lambda **kw: {})
    monkeypatch.setattr(vj, "run_duty", lambda n: ran.append(n) or {"rc": 0, "at": NOW, "seconds": 0, "last": ""})
    rec = vj.join(now=NOW, log="")
    assert ran == [] and "failed_spaces" not in rec, rec


def test_held_files_after_the_cycle_do_not_make_it_unconverged(data, monkeypatch):
    """The one door holds deletions, submodule pointers and refused files by rule and names them in its notes."""
    s = data["space"]("2-x")
    (s / "README.md").unlink()                             # a deletion the door will not commit
    _cycle(monkeypatch, 0, "ok")
    monkeypatch.setattr(vj, "run_duties", lambda **kw: {})
    monkeypatch.setattr(vj, "run_checkers", lambda: {})
    assert vj.join(now=NOW, log="")["converged"] is True
    assert not data["called"].exists()


def test_a_whole_join_contacts_no_remote_itself(data, monkeypatch):
    """Invariant 3: the cycle is the only network step (here a stand-in)."""
    s = data["space"]("2-x")
    (s / "x.md").write_text("x\n")
    _cycle(monkeypatch, 0, "ok")
    monkeypatch.setattr(vj, "run_duties", lambda **kw: {})
    monkeypatch.setattr(vj, "run_checkers", lambda: {})
    rec = vj.join(now=NOW, log="")
    assert rec["ahead_by"] == 1 and rec["converged"] is True
    assert not data["called"].exists()


# --- one reading of the job list ---------------------------------------------------------------------------------

def test_the_checker_is_found_in_the_same_job_list_as_the_duties(tmp_path):
    """The old run_independent_checker read manifest.yaml alone; a checker added by manifest.local.yaml was missed."""
    import yaml
    m = tmp_path / "manifest.yaml"
    m.write_text(yaml.safe_dump({"jobs": [
        {"name": "pull", "machine": "lap", "trigger": "join", "cmd": "python3 pull.py"},
        {"name": "check", "machine": "lap", "trigger": "join", "cmd": "job_verify_notify.sh --machine lap"},
        {"name": "elsewhere", "machine": "srv", "trigger": "join", "cmd": "job_verify.py"},
    ]}))
    assert vj.checkers(machine="lap", manifest=m) == ["check"]


def test_the_record_carries_what_dip_0046_names_and_no_more(data, monkeypatch):
    _cycle(monkeypatch, 0, "ok")
    monkeypatch.setattr(vj, "run_duties", lambda **kw: {})
    monkeypatch.setattr(vj, "run_checkers", lambda: {})
    vj.join(now=NOW, log="")
    rec = json.loads(vj.RECORD.read_text())
    assert {"joined_at", "arrived_at", "converged", "ahead_by", "behind_by", "blocked"} <= set(rec)
    assert not {"still_ahead", "still_unpublished_past_grace"} & set(rec)


# --- the owner's decisions, 15 December 2026 (SPEC.md, Decided) ---------------------------------------------------

def test_decided_3_the_checker_runs_when_the_sync_could_not_run_at_all(data, monkeypatch):
    """Decided 3: the Mac's job checker reports even when the sync failed without naming a space; no other duty runs."""
    _cycle(monkeypatch, 2, "=== cycle ===\nruntime init failed: no usable Python\n")
    ran = []
    monkeypatch.setattr(vj, "duties", lambda triggers, **kw: ["a-duty", "the-checker"])
    monkeypatch.setattr(vj, "checkers", lambda **kw: ["the-checker"])
    monkeypatch.setattr(vj, "gates", lambda **kw: {})
    monkeypatch.setattr(vj, "run_duty", lambda n: ran.append(n) or {"rc": 0, "at": NOW, "seconds": 0, "last": ""})
    rec = vj.join(now=NOW, log="")
    assert ran == ["the-checker"] and rec["converged"] is False and not vj.RECORD.exists()


def test_decided_4_there_is_no_status_command(monkeypatch, capsys):
    """Decided 4: reading join.json is enough."""
    import sys
    monkeypatch.setattr(sys, "argv", ["visitor_join.py", "--status"])
    with pytest.raises(SystemExit) as e:
        vj.main()
    assert e.value.code == 2


def test_the_checker_runs_once_per_join(data, monkeypatch):
    """Live trial, 15 December 2026: the checker is also a `join` duty, so it was started twice and the second start
    was refused ("already running") -- in the old join as well."""
    _cycle(monkeypatch, 0, "ok")
    ran = []
    monkeypatch.setattr(vj, "duties", lambda triggers, **kw: ["a-duty", "the-checker"])
    monkeypatch.setattr(vj, "checkers", lambda **kw: ["the-checker"])
    monkeypatch.setattr(vj, "gates", lambda **kw: {})
    monkeypatch.setattr(vj, "run_duty", lambda n: ran.append(n) or {"rc": 0, "at": NOW, "seconds": 0, "last": ""})
    rec = vj.join(now=NOW, log="")
    assert sorted(ran) == ["a-duty", "the-checker"] and set(rec["duties"]) == {"a-duty", "the-checker"}


# --- independent review of the rebuild, 15 December 2026 ---------------------------------------------------------

def test_review_a_space_with_no_remote_or_no_commit_is_skipped_as_the_sync_skips_it(data):
    """The one door calls these "single host: nothing to do"; an error here would keep the join unconverged for good."""
    s = data["space"]("2-x")
    git(s, "remote", "remove", "origin")
    subprocess.run(["git", "init", "-q", "-b", "main", str(data["root"] / "3-empty")], check=True)
    m = vj.measure()
    assert m["errors"] == [] and m["ahead"] == 0, m


def test_review_why_a_join_did_not_converge_is_written_down(data, monkeypatch):
    _cycle(monkeypatch, 0, "ok")
    bad = {"ahead": 0, "behind": 0, "gap": 0, "blocked": [], "errors": ["2-x: cannot compare main with origin/main"]}
    monkeypatch.setattr(vj, "measure", lambda **kw: bad)
    monkeypatch.setattr(vj, "run_checkers", lambda: {})
    vj.join(now=NOW, log="")
    assert json.loads(vj.ATTEMPT.read_text())["errors"] == bad["errors"]
    assert "cannot compare" in vj.LOG.read_text()


def test_review_a_clean_cycle_that_left_a_commit_unpushed_names_that_space_and_runs_the_duties(data, monkeypatch):
    """Offline, or the space was busy: the cycle ends 0 but a commit is still only here. That space waits alone."""
    _cycle(monkeypatch, 0, "converge 2-x: offline; this host will receive it when the network returns\n")
    after = {"ahead": 1, "behind": 0, "gap": 1, "blocked": ["2-x: 1 commit on main not on its remote"], "errors": []}
    calls = iter([{**after, "gap": 0, "blocked": []}, after])
    monkeypatch.setattr(vj, "measure", lambda **kw: next(calls))
    ran = []
    monkeypatch.setattr(vj, "duties", lambda triggers, **kw: ["a-duty"])
    monkeypatch.setattr(vj, "checkers", lambda **kw: [])
    monkeypatch.setattr(vj, "gates", lambda **kw: {})
    monkeypatch.setattr(vj, "run_duty", lambda n: ran.append(n) or {"rc": 0, "at": NOW, "seconds": 0, "last": ""})
    rec = vj.join(now=NOW, log="")
    assert rec["converged"] is False and rec["failed_spaces"] == ["2-x"] and ran == ["a-duty"]
