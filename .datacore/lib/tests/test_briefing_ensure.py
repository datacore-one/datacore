"""briefing_ensure: the box's briefing first; the Mac generates only from main.

18 December 2026: the box's briefing existed, but /today generated one on the
Mac first, from a development checkout 100 commits behind main, and got a
degraded briefing. These tests pin the two rules that would have prevented it.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import briefing_ensure as be


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repos(tmp_path):
    """An 'origin' with main two commits ahead of a dev checkout on an old branch."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    (origin / "f.txt").write_text("v1")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "v1")
    dev = tmp_path / "dev"
    _git(tmp_path, "clone", "-q", str(origin), str(dev))
    _git(dev, "checkout", "-qb", "feat/old")
    (dev / "local.txt").write_text("someone's uncommitted work")
    (origin / "f.txt").write_text("v2")
    _git(origin, "commit", "-qam", "v2")
    return origin, dev, tmp_path / "wt"


def test_main_worktree_is_created_at_origin_main(repos):
    origin, dev, wt = repos
    path = be.ensure_main_worktree(dev, wt)
    assert (path / "f.txt").read_text() == "v2"
    assert _git(path, "rev-parse", "HEAD") == _git(origin, "rev-parse", "main")
    # The dev checkout is untouched: same branch, its uncommitted file still there.
    assert _git(dev, "rev-parse", "--abbrev-ref", "HEAD") == "feat/old"
    assert (dev / "local.txt").exists()


def test_main_worktree_follows_main_on_the_next_run(repos):
    origin, dev, wt = repos
    be.ensure_main_worktree(dev, wt)
    (origin / "f.txt").write_text("v3")
    _git(origin, "commit", "-qam", "v3")
    be.ensure_main_worktree(dev, wt)
    assert (wt / "f.txt").read_text() == "v3"


def test_a_dirty_main_worktree_is_refused_not_reset(repos):
    _, dev, wt = repos
    be.ensure_main_worktree(dev, wt)
    (wt / "f.txt").write_text("edited by hand")
    with pytest.raises(be.NotClean):
        be.ensure_main_worktree(dev, wt)
    assert (wt / "f.txt").read_text() == "edited by hand"


def test_usable_artifact_needs_a_headline(tmp_path):
    p = tmp_path / "app-briefing.json"
    assert not be.usable(p)
    p.write_text(json.dumps({"sections": []}))
    assert not be.usable(p)
    p.write_text("{not json")
    assert not be.usable(p)
    p.write_text(json.dumps({"headline": "Ship it"}))
    assert be.usable(p)


def test_the_box_briefing_is_used_before_generating(tmp_path, monkeypatch):
    art = tmp_path / "app-briefing.json"
    calls = []

    def pull():
        calls.append("pull")
        art.write_text(json.dumps({"headline": "from the box"}))
        return True

    monkeypatch.setattr(be, "pull_from_box", pull)
    monkeypatch.setattr(be, "generate_from_main", lambda: calls.append("generate") or True)
    monkeypatch.setattr(be, "render", lambda: calls.append("render") or True)
    assert be.ensure(art) == "box"
    assert calls == ["pull", "render"]


def test_generates_from_main_only_when_the_box_has_none(tmp_path, monkeypatch):
    art = tmp_path / "app-briefing.json"
    calls = []

    def generate():
        calls.append("generate")
        art.write_text(json.dumps({"headline": "made on the mac"}))
        return True

    monkeypatch.setattr(be, "pull_from_box", lambda: calls.append("pull") or False)
    monkeypatch.setattr(be, "generate_from_main", generate)
    monkeypatch.setattr(be, "render", lambda: calls.append("render") or True)
    assert be.ensure(art) == "mac"
    assert calls == ["pull", "generate", "render"]
