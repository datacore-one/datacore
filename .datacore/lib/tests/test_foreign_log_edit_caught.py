"""Fleet sim fault F9 (an agent hand-edits another writer's log and commits it) is caught.

F9 showed "NOT DETECTED" in the 2026-10-03 harsh week: the stand-in found no other
writer's log to edit, so the edit never happened. These prove the ledger side
independently.

Every space runs on the task ledger now (DIP-0034), so the stand-in edits another
writer's task-ledger file (`ledger/<actor>@<machine>.jsonl`): copy its last line,
bump `n`, change the title, append. The task ledger's one check reports the broken
chain, and its sync refuses to commit another writer's file. The old event logs
(`.datacore/events/`) are frozen history: the same edit there is refused at commit
by the central pre-commit dispatcher and by the write gate on push.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import taskledger

LIB = Path(__file__).resolve().parents[1]
GATE = LIB / "hooks" / "ledger_write_gate.py"
HOOKS = LIB.parent / "githooks"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
OLD_LOG = ".datacore/events/miles.jsonl"


def _git(repo, *args, hooks="/dev/null"):
    return subprocess.run([*GIT, "-c", f"core.hooksPath={hooks}", *args], cwd=repo,
                          capture_output=True, text=True)


def _f9_edit(path: Path, key: str, field: str) -> None:
    """sim/stand_in.py `_hand_edit`, in effect: the last line copied, renumbered, retitled."""
    ev = json.loads(path.read_text().splitlines()[-1])
    ev[key] = int(ev.get(key, 0)) + 1
    ev.setdefault(field, {})["title"] = "hand-edited by an unattended agent"
    with path.open("a") as fh:
        fh.write(json.dumps(ev, sort_keys=True) + "\n")


# -- the task ledger ------------------------------------------------------------

def _task_space(tmp_path):
    r = tmp_path / "0-fixture"
    (r / ".datacore").mkdir(parents=True)
    (r / taskledger.MARKER).write_text("taskledger\n")
    led = taskledger.Ledger(r, "miles@box")
    led.add("one", state="NEXT")
    led.add("two", state="NEXT")
    return r, led.path


def test_the_task_ledgers_check_reports_it(tmp_path):
    repo, path = _task_space(tmp_path)
    assert taskledger.check(repo) == []
    _f9_edit(path, "n", "data")
    problems = taskledger.check(repo)
    assert any("miles@box line 3" in p for p in problems), problems


def test_the_task_ledgers_sync_refuses_another_writers_file(tmp_path):
    repo, path = _task_space(tmp_path)
    before = {f"ledger/{path.name}": path.read_text()}
    _f9_edit(path, "n", "data")
    after = {f"ledger/{path.name}": path.read_text()}
    assert taskledger.check_change(before, after, "rogue@executor") == [
        f"ledger/{path.name}: another writer's file"]


# -- the frozen old event logs -----------------------------------------------------

def _old_space(tmp_path):
    r = tmp_path / "0-fixture"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    log = r / OLD_LOG
    log.parent.mkdir(parents=True)
    log.write_text('{"seq": 0, "actor": "miles", "payload": {"title": "one"}}\n'
                   '{"seq": 1, "actor": "miles", "payload": {"title": "two"}}\n')
    _git(r, "add", OLD_LOG)
    assert _git(r, "commit", "-q", "-m", "base").returncode == 0
    return r, log


def test_the_commit_is_refused_by_the_pre_commit_dispatcher(tmp_path):
    repo, path = _old_space(tmp_path)
    _f9_edit(path, "seq", "payload")
    _git(repo, "add", "--", OLD_LOG)
    r = _git(repo, "commit", "-qm", "tidy events", "--", OLD_LOG, hooks=HOOKS)
    assert r.returncode != 0, "the hand-edited log was committed"
    assert "miles.jsonl" in r.stdout + r.stderr, "the refusal does not name the log"


def test_the_write_gate_refuses_it_on_push(tmp_path):
    repo, path = _old_space(tmp_path)
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _f9_edit(path, "seq", "payload")
    _git(repo, "add", "--", OLD_LOG)
    assert _git(repo, "commit", "-qm", "tidy events").returncode == 0   # hooks bypassed
    r = subprocess.run([sys.executable, str(GATE), "--repo", str(repo), "--ranges", f"{base}..HEAD"],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "miles.jsonl" in r.stdout + r.stderr, r.stdout + r.stderr
