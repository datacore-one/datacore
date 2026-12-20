"""Context privacy counterexamples replayed against core."""
import subprocess
from pathlib import Path
import context_merge

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

def _layers(d: Path, local: bool = True) -> None:
    (d / "CLAUDE.base.md").write_text("# Base\npublic\n")
    if local:
        (d / "CLAUDE.local.md").write_text("# Private\nmy journal path\n")

def test_private_layer_is_not_written_where_git_would_track_it(tmp_path):
    _git(tmp_path, "init", "-q")
    _layers(tmp_path)
    ok, warnings = context_merge.rebuild_context(tmp_path)
    assert not (tmp_path / "CLAUDE.md").exists(), "private layer written to an unignored path"
    assert ok is False
    assert any("gitignore" in w.lower() for w in warnings)

def test_private_layer_is_written_when_the_output_is_ignored(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("CLAUDE.md\n*.local.md\n")
    _layers(tmp_path)
    ok, warnings = context_merge.rebuild_context(tmp_path)
    assert ok and warnings == []
    assert "my journal path" in (tmp_path / "CLAUDE.md").read_text()

def test_an_ignored_but_tracked_output_is_refused(tmp_path):
    """git check-ignore reports a tracked file as not ignored: a .gitignore
    line does not untrack a file that is already in the index."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "CLAUDE.md").write_text("old\n")
    _git(tmp_path, "add", "CLAUDE.md")
    (tmp_path / ".gitignore").write_text("CLAUDE.md\n")
    _layers(tmp_path)
    ok, _ = context_merge.rebuild_context(tmp_path)
    assert ok is False
    assert (tmp_path / "CLAUDE.md").read_text() == "old\n"

def test_public_only_output_is_written_anywhere(tmp_path):
    _git(tmp_path, "init", "-q")
    _layers(tmp_path, local=False)
    ok, warnings = context_merge.rebuild_context(tmp_path)
    assert ok and warnings == []
    assert (tmp_path / "CLAUDE.md").exists()

def test_outside_any_repository_the_output_is_written(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    _layers(tmp_path)
    ok, warnings = context_merge.rebuild_context(tmp_path)
    assert ok and warnings == []
    assert (tmp_path / "CLAUDE.md").exists()
