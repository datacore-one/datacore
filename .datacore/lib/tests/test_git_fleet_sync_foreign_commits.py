"""The fleet sync never publishes commits it did not make onto a code repo's default branch.

2026-09-27 20:31Z an overnight task committed 93f3879 onto the nightshift
host's local `main` of the root Datacore repository (public). The next morning
the host's sweep (git_fleet_sync.py --execute --pull, datacore-fleet-sync.timer)
merged origin into that main twice and found the tree clean, so it pushed
nothing -- by luck. Had one agent-written file been left uncommitted, the sweep
would have committed it and pushed `HEAD` to origin/main: its own commit AND
the agent's, unreviewed, onto a public default branch.

The sweep lands UNCOMMITTED work; commits already on the branch are someone's
decision, and on a code repository that decision is a pull request the owner
merges. So:
  * code repo, local main ahead of origin with a commit the sweep did not make:
    nothing is pushed (not the agent's commit, not the sweep's own), the repo
    and the commit are named, and the run fails so the alert fires -- also when
    the tree is clean and there is nothing to commit;
  * a knowledge space keeps its existing path (its default branch IS where
    knowledge lands, DIP-0046);
  * a code repo's uncommitted work is neither committed nor pushed (owner, 16 December 2026).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import git_fleet_sync as fs  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(fs, "scheduled_run_active", lambda: False)
    monkeypatch.setattr(fs, "review_gate", lambda repo, branch: "")

    def _make(remote_name: str):
        origin = tmp_path / f"{remote_name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)], check=True)
        repo = tmp_path / "work"
        subprocess.run(["git", "init", "-q", "--initial-branch=main", str(repo)], check=True)
        for k, v in (("user.email", "t@example.invalid"), ("user.name", "T")):
            _git(repo, "config", k, v)
        _git(repo, "remote", "add", "origin", str(origin))
        (repo / "a.txt").write_text("base\n")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-qm", "base")
        _git(repo, "push", "-q", "-u", "origin", "main")
        _git(repo, "remote", "set-head", "origin", "main")
        return repo, origin
    return _make


def _agent_commit(repo: Path) -> str:
    (repo / "sprint_validate.py").write_text("# agent change\n")
    _git(repo, "add", "sprint_validate.py")
    _git(repo, "commit", "-qm", "sprint schema validation: close three failing-open holes")
    return _git(repo, "rev-parse", "HEAD")


def test_code_repo_with_an_agent_commit_on_main_is_not_pushed(make):
    repo, origin = make("datacore")                      # the root: code
    before = _git(origin, "rev-parse", "main")
    sha = _agent_commit(repo)
    (repo / "notes.md").write_text("left uncommitted by an agent\n")
    r = fs.sync_repo(repo, execute=True)
    assert _git(origin, "rev-parse", "main") == before, "the sweep published a commit it did not make"
    assert "PUSH REFUSED" in r["status"], r["status"]
    assert any(sha[:12] in f for f in r.get("foreign", [])), r


def test_clean_code_repo_ahead_of_origin_is_reported(make):
    repo, origin = make("datacore")
    sha = _agent_commit(repo)
    r = fs.sync_repo(repo, execute=True)
    assert any(sha[:12] in f for f in r.get("foreign", [])), r
    assert r["status"] != "clean"


def test_main_fails_and_names_the_repo_and_commit(make, capsys, monkeypatch, tmp_path):
    repo, origin = make("datacore")
    sha = _agent_commit(repo)
    monkeypatch.setattr(fs, "find_repos", lambda root: [repo])
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(tmp_path), "--execute"])
    assert fs.main() == 1
    out = capsys.readouterr().out
    assert "work" in out and sha[:12] in out


def _register(monkeypatch, tmp_path, repo, category):
    root = tmp_path / "install"
    (root / ".datacore" / "registry").mkdir(parents=True, exist_ok=True)
    (root / ".datacore" / "registry" / "repositories.yaml").write_text(
        f"repositories:\n  {repo}:\n    category: {category}\n    repo: {repo}\n")
    monkeypatch.setenv("DATACORE_ROOT", str(root))


def test_code_repo_uncommitted_work_is_neither_committed_nor_pushed(make, tmp_path, monkeypatch):
    """Owner, 16 December 2026 (decision 5): the sweep never pushes commits to a code repository, its own
    included. On 16 December it committed an agent's edit on Winston's pod and pushed it to core's main
    (a5e21d5c) with no pull request. The work stays uncommitted where it is, and the run names it."""
    _register(monkeypatch, tmp_path, "datacore", "code")
    repo, origin = make("datacore")
    before_origin, before_head = _git(origin, "rev-parse", "main"), _git(repo, "rev-parse", "HEAD")
    (repo / "notes.md").write_text("left uncommitted by an agent\n")
    r = fs.sync_repo(repo, execute=True)
    assert r["status"].startswith("HELD"), r["status"]
    assert "code repository" in r["status"] and "pull request" in r["status"]
    assert _git(origin, "rev-parse", "main") == before_origin
    assert _git(repo, "rev-parse", "HEAD") == before_head            # nothing committed either
    assert "notes.md" in _git(repo, "status", "--porcelain")
    assert any(path == "notes.md" for path, _ in r["skipped"])


def test_knowledge_space_keeps_its_direct_path(make, tmp_path, monkeypatch):
    # The repository registry is installation-private (gitignored since
    # 2026-10-17): a checkout registers nothing, so the install's own registry
    # is given here, naming the space by its remote, as a real one does.
    root = tmp_path / "install"
    (root / ".datacore" / "registry").mkdir(parents=True)
    (root / ".datacore" / "registry" / "repositories.yaml").write_text(
        "repositories:\n  2-datacore:\n    category: knowledge\n    repo: datacore-space\n")
    monkeypatch.setenv("DATACORE_ROOT", str(root))
    repo, origin = make("datacore-space")                # registered knowledge (2-datacore)
    _agent_commit(repo)
    (repo / "notes.md").write_text("journal\n")
    r = fs.sync_repo(repo, execute=True)
    assert r["status"].startswith("PUSHED"), r["status"]


def test_held_code_work_older_than_a_day_fails_the_run_and_names_the_host(make, tmp_path, monkeypatch, capsys):
    """SYN-5: work lands, or the owner is told which machine holds it (review of 16 December)."""
    import os, time
    _register(monkeypatch, tmp_path, "datacore", "code")
    repo, origin = make("datacore")
    f = repo / "notes.md"
    f.write_text("left uncommitted by an agent\n")
    monkeypatch.setattr(fs, "find_repos", lambda root: [repo])
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(tmp_path), "--execute"])
    assert fs.main() == 0                                            # fresh: named, not failed
    old = time.time() - fs.STRANDED_AFTER_S - 60
    os.utime(f, (old, old))
    assert fs.main() == 1
    out = capsys.readouterr().out
    assert "notes.md" in out and "code repository" in out


def test_an_unregistered_repo_keeps_the_old_path(make, tmp_path, monkeypatch):
    """Only a repository the registry classifies as code is held; one it cannot classify keeps the sweep's path
    (the promise evals' fixtures are unregistered), as before."""
    (tmp_path / "empty-install").mkdir()
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path / "empty-install"))
    repo, origin = make("datacore")
    (repo / "notes.md").write_text("left uncommitted by an agent\n")
    r = fs.sync_repo(repo, execute=True)
    assert r["status"].startswith("PUSHED"), r["status"]


def test_junk_in_a_code_repository_is_not_held_work(make, tmp_path, monkeypatch, capsys):
    """Review round 2, B: an agent backup file is junk; it never fails the run, however old."""
    import os, time
    _register(monkeypatch, tmp_path, "datacore", "code")
    repo, origin = make("datacore")
    junk = repo / "bot.py.bak-20261214"
    junk.write_text("old copy\n")
    old = time.time() - fs.STRANDED_AFTER_S - 60
    os.utime(junk, (old, old))
    r = fs.sync_repo(repo, execute=True)
    assert not r.get("held_code"), r
    monkeypatch.setattr(fs, "find_repos", lambda root: [repo])
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(tmp_path), "--execute"])
    assert fs.main() == 0


def test_a_held_deletion_ages_into_an_alert(make, tmp_path, monkeypatch):
    """Review round 2, C: a deleted file has no time of its own; the held work still ages."""
    import os, time
    _register(monkeypatch, tmp_path, "datacore", "code")
    repo, origin = make("datacore")
    (repo / "a.txt").unlink()
    old = time.time() - fs.STRANDED_AFTER_S - 60
    os.utime(repo, (old, old))
    r = fs.sync_repo(repo, execute=True)
    assert r.get("held_code") == ["a.txt"] and r.get("held_code_oldest") is not None
    monkeypatch.setattr(fs, "find_repos", lambda root: [repo])
    monkeypatch.setattr(sys, "argv", ["git_fleet_sync.py", str(tmp_path), "--execute"])
    assert fs.main() == 1
