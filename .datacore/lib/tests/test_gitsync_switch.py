"""The switch to the one door for git sync (fat-loss steps 11 and 12): each live caller in READERS.md runs
gitsync when the repository's marker says so, and the old code when it does not. One lock for all of them,
held by the overnight run while a task runs (owner's requirement 3, 13 December 2026)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

import gitsync
from tests.test_gitsync import clone, git, make_origin, private_home, push_change, write  # noqa: F401


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A Data root holding one space (a clone with a remote), registered by its own marker."""
    origin, a = make_origin(tmp_path, files={".datacore/config.yaml": "name: x\n", ".datacore/ledger-phase": "taskledger\n",
                                             "ledger/w@mac.jsonl": '{"n":1}\n'})
    r = tmp_path / "Data"
    r.mkdir()
    space = r / "2-space"
    a.rename(space)
    monkeypatch.setenv("DATACORE_ROOT", str(r))
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "w@mac")
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", f"cat >> {tmp_path / 'alerts.txt'}")
    return r, space, origin


def on(space):
    (space / ".datacore" / "sync-phase").write_text("gitsync\n")


def published(origin, path):
    return subprocess.run(["git", "-C", str(origin), "cat-file", "-e", f"main:{path}"]).returncode == 0


def test_the_task_ledgers_cycle_runs_the_one_door_under_the_marker(root):
    import taskledger
    r, space, origin = root
    write(space, "journal/today.md", "a session's work\n")
    taskledger.cycle(space)
    assert not published(origin, "journal/today.md"), "without the marker the old cycle commits only the ledger"
    on(space)
    out = taskledger.cycle(space)
    assert published(origin, "journal/today.md") and out["refused"] == "", out


def test_a_held_space_is_refused_by_the_cycle_and_its_ledger_still_goes_out(root, tmp_path):
    import taskledger
    r, space, origin = root
    on(space)
    git(space, "checkout", "-q", "-b", "side")
    write(space, "ledger/w@mac.jsonl", '{"n":1}\n{"n":2}\n')
    out = taskledger.cycle(space)
    assert "on branch side" in out["refused"]
    assert git(origin, "show", "main:ledger/w@mac.jsonl") == '{"n":1}\n{"n":2}'
    assert "2-space" in (tmp_path / "alerts.txt").read_text(), "the first refusal alerts"


def test_a_cycle_that_finds_the_space_busy_is_not_a_failure(root):
    import taskledger
    from tests.test_gitsync import hold_in_another_process
    r, space, origin = root
    on(space)
    holder = hold_in_another_process(space)
    try:
        out = taskledger.cycle(space, wait=0.2)
    finally:
        holder.kill()
        holder.wait()
    assert out["refused"] == "" and out["problems"] == [], out


def test_every_old_lock_is_the_one_door_lock(root):
    import ledger_transport
    import taskledger
    r, space, origin = root
    with taskledger._repo_lock(space):
        assert gitsync.held(space)
    with ledger_transport._repo_lock(space):
        assert gitsync.held(space)
    assert not gitsync.held(space)


def test_the_transports_converge_and_sync_run_the_one_door_under_the_marker(root):
    import ledger_transport as T
    r, space, origin = root
    on(space)
    write(space, "notes/a.md", "a\n")
    res = T.converge(space, root=r)
    assert res.ok and res.reason.startswith("gitsync"), res
    assert published(origin, "notes/a.md")
    reg = r / ".datacore" / "registry"
    reg.mkdir(parents=True)
    (reg / "repositories.yaml").write_text("repositories:\n  2-space:\n    category: knowledge\n    repo: space\n")
    write(space, "notes/b.md", "b\n")
    assert T.sync_outcomes(r) == [("2-space", "knowledge", "synced")]
    assert published(origin, "notes/b.md")


def test_the_fleet_sync_sends_switched_repositories_through_the_one_door(root, monkeypatch, capsys):
    import git_fleet_sync as F
    r, space, origin = root
    on(space)
    git(space, "add", ".datacore/sync-phase")
    git(space, "commit", "-q", "-m", "switch")  # the marker lands by its own commit
    write(space, "notes/c.md", "c\n")
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(r), "--execute", "--pull"])
    monkeypatch.setattr(F, "find_repos", lambda root: [space])
    assert F.main() == 0
    assert published(origin, "notes/c.md")
    assert "Committed 1 file(s)" in capsys.readouterr().out  # the fleet sync's job contract reads this line


def test_the_fleet_sync_fails_on_a_held_repository(root, monkeypatch, capsys):
    import git_fleet_sync as F
    r, space, origin = root
    on(space)
    git(space, "checkout", "-q", "-b", "side")
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(r), "--execute", "--pull"])
    monkeypatch.setattr(F, "find_repos", lambda root: [space])
    assert F.main() == 1
    assert "FAIL" in capsys.readouterr().out


def test_the_overnight_run_holds_the_spaces_sync_lock_while_a_task_runs(root, monkeypatch):
    import taskrun
    r, space, origin = root
    seen = []
    monkeypatch.setattr(taskrun, "one", lambda sp, *a, **k: (seen.append(gitsync.held(sp)), ({}, False))[1])
    taskrun.one_locked(space, {"id": "t"})
    assert seen == [True] and not gitsync.held(space)


def test_the_command_line_says_whether_a_repository_is_switched(root):
    r, space, origin = root
    cmd = [sys.executable, gitsync.__file__, "switched", str(space), "--root", str(r)]
    assert subprocess.run(cmd).returncode == 1
    on(space)
    assert subprocess.run(cmd).returncode == 0


def test_a_partial_report_keeps_the_other_repositories_alert_record(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", f"cat >> {tmp_path / 'alerts.txt'}; echo >> {tmp_path / 'alerts.txt'}")
    st = tmp_path / "state"
    b = lambda n: {"repo": f"/r/{n}", "name": n, "state": "blocked", "why": "on branch x, not main", "notes": []}
    gitsync.report([b("one"), b("two")], st)
    gitsync.report([b("one")], st, partial=True)  # a door syncing one space only
    gitsync.report([b("one"), b("two")], st)
    assert (tmp_path / "alerts.txt").read_text().count("two:") == 1, "two was not forgotten by a partial report"
    assert json.loads((st / "sync-reported.json").read_text()).keys() >= {"BLOCKED two: on branch x, not main"}



def test_review1_the_old_cycle_finds_a_space_busy_while_a_task_runs_and_that_is_not_a_failure(root, monkeypatch, tmp_path):
    import taskledger
    from tests.test_gitsync import hold_in_another_process
    r, space, origin = root
    (tmp_path / "state").mkdir(exist_ok=True)
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    (tmp_path / "state" / "gitsync-off").write_text("off\n")  # the old path
    import time
    holder = hold_in_another_process(space)
    try:
        t0 = time.monotonic()
        out = taskledger.cycle(space, wait=0.3)
        took = time.monotonic() - t0
    finally:
        holder.kill()
        holder.wait()
    assert took < 10, "it waited for the running task instead of saying busy"
    assert out["refused"] == "" and out["problems"] == [], out


def test_review1_sync_outcomes_without_code_leaves_code_repositories_alone(root, monkeypatch):
    import ledger_transport as T
    r, space, origin = root
    (r / ".datacore").mkdir(exist_ok=True)
    (r / ".datacore" / "sync-phase").write_text("gitsync\n")
    code_origin, code = make_origin(r.parent, name="mod")
    mod = r / ".datacore" / "modules" / "mod"
    mod.parent.mkdir(parents=True)
    code.rename(mod)
    reg = r / ".datacore" / "registry"
    reg.mkdir(parents=True)
    (reg / "repositories.yaml").write_text("repositories:\n  .datacore/modules/mod:\n    category: code\n    repo: mod\n")
    called = []
    monkeypatch.setattr(gitsync, "sync_repo", lambda *a, **k: called.append(a) or gitsync.result(a[0], "current"))
    T.sync_outcomes(r, include_code=False)
    assert called == []



def test_review2_a_door_hold_still_lets_the_fleet_sync_print_its_own_checks(root, monkeypatch, capsys):
    import git_fleet_sync as F
    r, space, origin = root
    on(space)
    git(space, "checkout", "-q", "-b", "side")  # the door holds this one
    old = r / "1-old"
    old.mkdir()
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(r), "--execute", "--pull"])
    monkeypatch.setattr(F, "find_repos", lambda root: [space, old])
    monkeypatch.setattr(F, "sync_repo", lambda repo, *a: {
        "name": "1-old", "branch": "main", "status": "clean", "committed": [], "skipped": [], "hook_refused": ["x.md"]})
    monkeypatch.setattr(F, "stranded_branches", lambda repo, now=None: [])
    assert F.main() == 1
    printed = capsys.readouterr().out
    assert "held by the one door" in printed and "1-old: x.md" in printed


def test_review2_a_broken_registry_never_stops_the_fleet_sync(root, monkeypatch, capsys):
    import git_fleet_sync as F
    r, space, origin = root
    on(space)
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(r), "--execute", "--pull"])
    monkeypatch.setattr(F, "find_repos", lambda root: [space])
    monkeypatch.setattr(gitsync, "registry", lambda root: 1 / 0)
    seen = []
    monkeypatch.setattr(F, "sync_repo", lambda repo, *a: seen.append(repo) or {
        "name": repo.name, "branch": "main", "status": "clean", "committed": [], "skipped": []})
    monkeypatch.setattr(F, "stranded_branches", lambda repo, now=None: [])
    F.main()
    assert seen == [space], "the repository went the old way instead of stopping the sweep"


def test_unregistered_root_with_sync_phase_never_routes_as_knowledge(tmp_path, monkeypatch):
    import git_fleet_sync as F
    import ledger_transport as T
    origin, repo = make_origin(tmp_path / "src", name="core", files={".datacore/sync-phase": "gitsync\n", "app.py": "v1\n"})
    r = tmp_path / "Data"
    repo.rename(r)
    monkeypatch.setenv("DATACORE_ROOT", str(r))
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    assert gitsync.category(r, r, {}) is None
    assert not gitsync.switched(r, r)
    assert T._through_gitsync(r, r) is None
    called = []
    monkeypatch.setattr(gitsync, "sync_repo", lambda *a, **k: called.append(a) or gitsync.result(a[0], "current"))
    monkeypatch.setattr(F, "find_repos", lambda root: [r])
    monkeypatch.setattr(F, "sync_repo", lambda repo, *a: {
        "name": repo.name, "branch": "main", "status": "clean", "committed": [], "skipped": []})
    monkeypatch.setattr(F, "stranded_branches", lambda repo, now=None: [])
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(r), "--execute", "--pull"])
    F.main()
    assert called == [], "unregistered root must never route into gitsync as knowledge"
