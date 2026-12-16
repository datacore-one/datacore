"""A space synced by hand (owner, 15 December 2026): its marker `.datacore/sync-phase` says `manual`, and no
scheduled sync touches its remote -- the hourly cycle, the one door, the old fleet sync and the daily
comparison each skip it, say so in one line, and do not count it as a failure. The space's remote here is a
trap: any fetch, push or ls-remote against it leaves a file behind."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import gitsync
from tests.test_gitsync import git, make_origin, private_home, write  # noqa: F401

LIB = Path(gitsync.__file__).resolve().parent


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A Data root with one space on the task ledger whose marker says `manual`, and whose remote is a trap."""
    origin, a = make_origin(tmp_path, files={".datacore/config.yaml": "name: x\n",
                                             ".datacore/ledger-phase": "taskledger\n",
                                             ".datacore/sync-phase": "manual\n",
                                             "ledger/w@mac.jsonl": '{"n":1}\n'})
    r = tmp_path / "Data"
    r.mkdir()
    space = r / "10-byhand"
    a.rename(space)
    called = tmp_path / "remote-was-called"
    for side in ("upload-pack", "receive-pack"):  # every fetch, pull, ls-remote and push runs one of these
        trap = tmp_path / f"trap-{side}"
        trap.write_text(f'#!/bin/sh\ntouch "{called}"\nexec git {side} "$@"\n')
        trap.chmod(0o755)
        git(space, "config", f"remote.origin.{side.replace('-', '')}", str(trap))
    write(space, "journal/today.md", "work that would be published\n")  # something a sync would want to push
    monkeypatch.setenv("DATACORE_ROOT", str(r))
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "w@mac")
    return r, space, called


def test_the_trap_springs_when_the_remote_is_contacted(root):
    r, space, called = root
    git(space, "fetch", "origin", check=False)
    assert called.exists(), "without this the other tests would prove nothing"


def test_the_one_door_skips_it_says_so_once_and_does_not_fail(root):
    r, space, called = root
    assert gitsync.run(r) == 0
    state = gitsync.state_dir()
    notes = (state / "sync-attention.txt").read_text().splitlines()
    assert [l for l in notes if "10-byhand" in l] == ["BY-HAND 10-byhand: synced by hand; no scheduled sync contacts it"]
    assert (state / "sync-status.txt").read_text().startswith("OK ")
    assert not called.exists(), "the remote of a space synced by hand was contacted"


def test_the_hourly_cycle_of_the_task_ledger_skips_it_without_a_failure(root):
    import taskledger
    r, space, called = root
    out = taskledger.cycle(space)
    assert out["refused"] == "" and out["problems"] == [], out
    assert out["warnings"] == ["by-hand: synced by hand; no scheduled sync contacts it"]
    assert not called.exists()


def test_the_old_fleet_sync_skips_it(root):
    import git_fleet_sync
    r, space, called = root
    res = git_fleet_sync.sync_repo(space, execute=True, pull=True)
    assert res["status"].startswith("SKIP") and "by hand" in res["status"], res
    assert not called.exists()


def test_the_daily_comparison_leaves_it_out(root):
    import gitsync_compare
    r, space, called = root
    assert gitsync_compare.spaces(r) == []


def test_the_hourly_cycle_script_ends_ok_when_it_is_the_only_space_not_synced(root, tmp_path):
    r, space, called = root
    env = {**os.environ, "DATACORE_PYTHON": sys.executable}
    proc = subprocess.run(["bash", str(LIB / "ledger_phase1_cycle.sh")], env=env, capture_output=True, text=True,
                          timeout=300)
    status = (gitsync.state_dir() / "phase1-cycle-status.txt").read_text()
    assert proc.returncode == 0 and status.startswith("OK "), proc.stdout + proc.stderr
    assert "synced by hand" in proc.stdout
    assert not called.exists()


def test_the_joins_measure_does_not_fetch_it(root, monkeypatch):
    """The Mac's join measures every space before and after its cycle (visitor_join.measure; until 15 Dec with a fetch)."""
    import visitor_join
    r, space, called = root
    (space / ".datacore" / "events").mkdir()
    monkeypatch.setattr(visitor_join, "ROOT", r)
    visitor_join.measure(fetch=True, sleep_log="")
    assert not called.exists()


# --- independent review, 15 December 2026 -------------------------------------------------------------------


def test_the_trap_springs_on_push_and_ls_remote_too(root):
    r, space, called = root
    git(space, "ls-remote", "origin", check=False)
    assert called.exists()
    called.unlink()
    git(space, "push", "origin", "main", check=False)
    assert called.exists()


def test_review1_the_old_transport_door_skips_it(root):
    """ledger_transport.converge and sync_outcomes (the box's 15-minute sync, /sync, /today, /tomorrow)."""
    import ledger_transport
    r, space, called = root
    (r / ".datacore" / "registry").mkdir(parents=True)
    (r / ".datacore" / "registry" / "repositories.yaml").write_text(
        "repositories:\n  10-byhand:\n    category: knowledge\n")
    res = ledger_transport.converge(space, root=r)
    assert res.ok and "by-hand" in str(res.reason) + json.dumps(res.context, default=str), res
    assert ledger_transport.sync_outcomes(r, include_code=False) == [("10-byhand", "knowledge", "by-hand")]
    assert git(space, "log", "-1", "--format=%s") == "seed", "nothing may be committed for a sync"
    assert not called.exists()


def test_review2_an_agents_wrap_up_does_not_push_it(root, monkeypatch):
    import wrap_up_mechanics as wm
    r, space, called = root
    monkeypatch.setattr(wm, "DATACORE_ROOT", r)
    monkeypatch.setattr(wm, "spaces", lambda: [space])
    monkeypatch.setattr(wm, "session_files", lambda: ([str(space / "journal/today.md")], None))
    out = wm.finalize_session_scope(dry_run=False)
    [entry] = [e for e in out["pushes"] if e["repo"] == "10-byhand"]
    assert entry["ok"] is None and "by hand" in entry["note"], entry
    assert not called.exists()


def test_review3_a_project_inside_it_is_synced_by_hand_too(root, tmp_path):
    import git_fleet_sync
    r, space, called = root
    origin, project = make_origin(tmp_path, name="proj")
    (space / "2-projects").mkdir()
    project = project.rename(space / "2-projects" / "proj")
    trap = tmp_path / "trap-upload-pack"
    git(project, "config", "remote.origin.uploadpack", str(trap))
    git(project, "config", "remote.origin.receivepack", str(tmp_path / "trap-receive-pack"))
    assert gitsync.by_hand(project)
    assert git_fleet_sync.sync_repo(project, execute=True, pull=True)["status"].startswith("SKIP")
    assert not called.exists()


def test_review4_its_unpushed_work_is_not_a_fleet_sync_failure(root, monkeypatch, capsys):
    import git_fleet_sync
    r, space, called = root
    monkeypatch.setattr(git_fleet_sync, "stranded_branches", lambda repo: [("side", 3, 1.0)])
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(r), "--execute", "--pull"])
    git_fleet_sync.main()
    assert "work older than a day" not in capsys.readouterr().out
    assert not called.exists()


def test_review6_the_marker_is_read_without_regard_to_case(root):
    r, space, called = root
    (space / ".datacore" / "sync-phase").write_text("Manual\n")
    assert gitsync.by_hand(space)


# --- second review, 15 December 2026 ------------------------------------------------------------------------------


def test_review2_1_the_wrap_up_audit_does_not_score_what_it_left_for_a_person(root, monkeypatch):
    import wrap_up_mechanics as wm
    r, space, called = root
    monkeypatch.setattr(wm, "DATACORE_ROOT", r)
    monkeypatch.setattr(wm, "spaces", lambda: [space])
    scored, _ = wm.session_scope_rows([str(space / "journal/today.md")], [{"repo": "10-byhand", "unpushed_commits": 2, "dirty_files": 1}])
    assert scored["ok"] is True, scored


def test_review2_2_a_marker_above_the_data_root_does_not_count(root, tmp_path):
    r, space, called = root
    (space / ".datacore" / "sync-phase").write_text("gitsync\n")
    (r / ".datacore").mkdir(exist_ok=True)
    (r / ".datacore" / "sync-phase").write_text("manual\n")   # the root's marker is for code repositories
    (tmp_path / ".datacore").mkdir(exist_ok=True)
    (tmp_path / ".datacore" / "sync-phase").write_text("manual\n")
    assert not gitsync.by_hand(space)


def test_review2_2_the_nearest_marker_decides(root, tmp_path):
    r, space, called = root
    project = space / "2-projects" / "p"
    (project / ".datacore").mkdir(parents=True)
    (project / ".datacore" / "sync-phase").write_text("gitsync\n")
    assert not gitsync.by_hand(project) and gitsync.by_hand(space / "2-projects" / "q")


def test_review2_3_the_old_doors_word_for_it_is_by_hand_not_clean(root):
    import ledger_transport
    r, space, called = root
    (r / ".datacore" / "registry").mkdir(parents=True)
    (r / ".datacore" / "registry" / "repositories.yaml").write_text(
        "repositories:\n  10-byhand:\n    category: knowledge\n")
    assert ledger_transport.sync_repo(space, quiet=True, root=r) == "by-hand"
    assert not called.exists()
