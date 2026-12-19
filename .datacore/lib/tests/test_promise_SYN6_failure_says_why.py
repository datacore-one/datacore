"""SYN-6: When sync fails it says why in plain terms (offline, access denied,
conflict) and never reports success.

Kind: deterministic, end to end through real git. Each space holds local work
that must be sent; then one of three causes blocks the sync:
  * offline -- origin is `git@example.invalid:...` and ssh (GIT_SSH_COMMAND,
    a stub) answers the way an unreachable host does ("connect ... timed out");
  * denied  -- the same stub answers "Permission denied (publickey)";
  * conflict -- a real bare origin that changed the same line.

Entry points: gitsync.sync_repo, gitsync.main and the gitsync subprocess CLI.

Promise: the words say the cause (offline / denied|access|auth / conflict),
and nothing says success (clean, synced, PUSHED, exit 0).

Seeded failure: the pre-OI-10 fleet sweep, where a pull that failed for any
reason printed "PULL CONFLICT" and a failed push left the run at exit 0.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
STDERR = {
    "offline": "ssh: connect to host example.invalid port 22: Operation timed out",
    "denied": "git@example.invalid: Permission denied (publickey).",
}
WORDS = {"offline": r"offline", "denied": r"denied|access|auth", "conflict": r"conflict"}
SUCCESS = re.compile(r"\bclean\b|synced|PUSHED|converged\b(?! but)")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)


@pytest.fixture
def space(tmp_path, monkeypatch, request):
    cause = request.param
    monkeypatch.setenv("DATACORE_ACTOR", "tester")
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "true")
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(origin)], check=True, timeout=60)
    root = tmp_path / "Data"
    (root / ".datacore" / "registry").mkdir(parents=True)
    (root / ".datacore" / "registry" / "repositories.yaml").write_text(
        "repositories:\n  9-fixture:\n    category: knowledge\n")
    sp = root / "9-fixture"
    subprocess.run(["git", "clone", "-q", str(origin), str(sp)], check=True, timeout=60)
    for k, v in (("user.email", "t@t"), ("user.name", "t"), ("core.hooksPath", str(hooks))):
        _git(sp, "config", k, v)
    (sp / "note.md").write_text("one\ntwo\nthree\n")
    _git(sp, "add", "-A")
    _git(sp, "commit", "-qm", "seed")
    assert _git(sp, "push", "-q", "-u", "origin", "HEAD:main").returncode == 0
    _git(sp, "remote", "set-head", "origin", "main")
    if cause == "conflict":
        other = tmp_path / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, timeout=60)
        for k, v in (("user.email", "o@t"), ("user.name", "o"), ("core.hooksPath", str(hooks))):
            _git(other, "config", k, v)
        (other / "note.md").write_text("one\nTWO elsewhere\nthree\n")
        _git(other, "commit", "-qam", "elsewhere")
        assert _git(other, "push", "-q", "origin", "main").returncode == 0
        (sp / "note.md").write_text("one\nTWO here\nthree\n")
        # A committed code conflict is genuinely unresolved; knowledge sync
        # can preserve both versions of a note and legitimately succeed.
        assert _git(sp, "commit", "-qam", "local conflicting code").returncode == 0
        (root / ".datacore/registry/repositories.yaml").write_text(
            "repositories:\n  9-fixture: {category: code}\n")
    else:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        stub = bindir / "ssh"
        stub.write_text(f"#!/bin/sh\necho called >> '{tmp_path / 'ssh-called'}'\n"
                        f"echo '{STDERR[cause]}' >&2\nexit 255\n")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", str(bindir) + ":" + os.environ["PATH"])
        _git(sp, "remote", "set-url", "origin", "git@example.invalid:owner/9-fixture.git")
        (sp / "work.md").write_text("local work to send\n")
    return cause, root, sp, tmp_path


CAUSES = ["offline", "denied", "conflict"]


def _check(entry: str, cause: str, words: str, failed: bool) -> None:
    assert failed, f"{entry} reported success on {cause}: {words!r}"
    assert re.search(WORDS[cause], words, re.I), f"{entry} did not say {cause!r}: {words!r}"
    assert not SUCCESS.search(words), f"{entry} used a success word on {cause}: {words!r}"


@pytest.mark.parametrize("space", CAUSES, indirect=True)
def test_repository_sync_names_the_cause(space):
    import gitsync
    cause, root, sp, _ = space
    outcome = gitsync.sync_repo(sp, "code" if cause == "conflict" else "knowledge")
    if cause != "conflict":
        assert (root.parent / "ssh-called").is_file(), "network refusal fixture was not exercised"
    words = outcome["state"] + ": " + outcome["why"]
    _check("repository", cause, words, outcome["state"] not in gitsync.CALM)


@pytest.mark.parametrize("space", CAUSES, indirect=True)
def test_fleet_sync_names_the_cause(space, capsys):
    import gitsync
    cause, root, sp, _ = space
    code = gitsync.main(["run", "--root", str(root)])
    if cause != "conflict":
        assert (root.parent / "ssh-called").is_file(), "network refusal fixture was not exercised"
    _check("fleet", cause, capsys.readouterr().out, code != 0)


@pytest.mark.parametrize("space", CAUSES, indirect=True)
def test_sync_cli_names_the_cause(space):
    cause, root, sp, tmp = space
    env = {**os.environ, "DATACORE_STATE": str(tmp / "state"),
           "DATACORE_ALERT_COMMAND": "true", "GIT_CONFIG_GLOBAL": "/dev/null"}
    r = subprocess.run([sys.executable, str(LIB / "gitsync.py"), "run", "--root", str(root)],
                       env=env, capture_output=True, text=True, timeout=60)
    if cause != "conflict":
        assert (tmp / "ssh-called").is_file(), "network refusal fixture was not exercised"
    line = next((line for line in r.stdout.splitlines() if "9-fixture" in line), "")
    _check("cli", cause, line, bool(line) and r.returncode != 0)
