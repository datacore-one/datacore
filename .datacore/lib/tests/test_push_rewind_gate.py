"""Owner decision L9 (2026-09-23): both remaining pushers run the publication gate.

ledger_transport._push_with_retry and knowledge_commit._push_commit /
_push_converging call git_relay.publication_forks before pushing, so a commit
that rewinds a ledger file origin already holds is never published. Every space
runs on the task ledger (DIP-0034), so the files are `ledger/<writer>.jsonl`:
a copy rewound to two lines and re-appended is a valid file on its own, and a
rewind only relative to origin. Moved here from test_decisions_ledger_b.py when
the old event ledger was deleted.

Lean: DatacoreSpec/GitFleet.lean (never_push_a_fork_all_pushers).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import taskledger

WRITER = "w@host"
LOG = f"ledger/{WRITER}.jsonl"


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _clone_with_pushed_log(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)], check=True)
    work = tmp_path / "1-space"
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false"),
                       ("core.hooksPath", str(work / ".git" / "hooks"))):
        _git(work, "config", key, value)
    (work / ".gitignore").write_text(".datacore/state/\n")
    (work / ".datacore").mkdir()
    (work / taskledger.MARKER).write_text("taskledger\n")
    led = taskledger.Ledger(work, WRITER)
    for i in range(3):
        led.add(f"base {i}")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "base ledger")
    _git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    _git(work, "branch", "-M", "main")
    _git(work, "branch", "--set-upstream-to=origin/main", "main")
    _git(work, "remote", "set-head", "origin", "main")
    return origin, work


def _rewrite_log(work: Path, tmp_path: Path) -> str:
    """Rewind the writer's file to two lines and re-append: a valid file, and a rewind."""
    path = work / LOG
    keep = path.read_text().splitlines()[:2]
    alt = tmp_path / "alt"
    (alt / "ledger").mkdir(parents=True)
    (alt / LOG).write_text("\n".join(keep) + "\n")
    taskledger.Ledger(alt, WRITER).add("rewritten")
    path.write_text((alt / LOG).read_text())
    assert taskledger.check(work) == []          # valid on its own
    _git(work, "commit", "-qam", "rewrite")
    return _git(work, "rev-parse", "HEAD")


def _origin_log(origin: Path) -> str:
    return _git(origin, "show", f"main:{LOG}")


def test_transport_push_refuses_a_rewind_and_names_the_recovery(tmp_path):
    import ledger_transport as lt
    origin, work = _clone_with_pushed_log(tmp_path)
    before = _origin_log(origin)
    _rewrite_log(work, tmp_path)
    result = lt._push_with_retry(work, "main")
    assert not result.ok
    assert "ledger rewind" in result.reason
    assert "taskledger.py" in result.reason
    assert result.context["ledger_fork"]
    assert _origin_log(origin) == before


def test_transport_push_still_publishes_an_append(tmp_path):
    import ledger_transport as lt
    origin, work = _clone_with_pushed_log(tmp_path)
    taskledger.Ledger(work, WRITER).add("more")
    _git(work, "commit", "-qam", "append")
    assert lt._push_with_retry(work, "main").ok
    assert len(_origin_log(origin).splitlines()) == 4


def test_knowledge_push_refuses_a_rewind_and_names_the_recovery(tmp_path, monkeypatch):
    import knowledge_commit as kc
    import publication_history
    # Receipt verification is a separate gate with its own tests; bypass it so
    # the rewind gate is what this exercises.
    monkeypatch.setattr(publication_history, "require_verified", lambda *a, **k: None)
    origin, work = _clone_with_pushed_log(tmp_path)
    before = _origin_log(origin)
    sha = _rewrite_log(work, tmp_path)
    with pytest.raises(kc.GitError, match="ledger rewind") as exc:
        kc._push_commit(work, "main", sha)
    assert "taskledger.py" in str(exc.value)
    assert not exc.value.non_fast_forward
    assert _origin_log(origin) == before
    assert len(before.splitlines()) == 3        # origin still holds its three lines


def test_knowledge_push_still_publishes_an_append(tmp_path, monkeypatch):
    import knowledge_commit as kc
    import publication_history
    monkeypatch.setattr(publication_history, "require_verified", lambda *a, **k: None)
    origin, work = _clone_with_pushed_log(tmp_path)
    taskledger.Ledger(work, WRITER).add("more")
    _git(work, "commit", "-qam", "append")
    kc._push_commit(work, "main", _git(work, "rev-parse", "HEAD"))
    assert len(_origin_log(origin).splitlines()) == 4


def test_knowledge_integration_path_refuses_a_rewind(tmp_path, monkeypatch):
    """Non-fast-forward: _push_converging integrates merge(origin, sha) and
    pushes THAT. The merged tree still carries the rewound file."""
    import knowledge_commit as kc
    import publication_history
    monkeypatch.setattr(publication_history, "require_verified", lambda *a, **k: None)
    origin, work = _clone_with_pushed_log(tmp_path)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, capture_output=True)
    for key, value in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false"),
                       ("core.hooksPath", str(other / ".git" / "hooks"))):
        _git(other, "config", key, value)
    (other / "unrelated.md").write_text("another writer\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "unrelated")
    _git(other, "push", "-q", "origin", "HEAD:refs/heads/main")
    before = _origin_log(origin)
    sha = _rewrite_log(work, tmp_path)
    with pytest.raises(kc.LedgerForkRefused, match="taskledger.py"):
        kc._push_converging(work, "main", sha)
    assert _origin_log(origin) == before
