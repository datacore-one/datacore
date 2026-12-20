"""One way in: a switched space's task list is a read-only print of the task ledger.

In a space whose `.datacore/ledger-phase` says `taskledger`:
  * next_actions.org is printed by the task ledger; a direct write to it through
    the org transaction is refused with the adapter command to use;
  * the adapter applies a change to a scratch copy of the print and records the
    difference as task-ledger lines, then prints the list again;
  * a hand edit to the print is turned into adapter commands by the editor hook
    (`org_readonly.py hook`), or refused with the command to use, and a refused
    edit is saved to a file the message names;
  * the trial checker compares the list's tasks with the ledger's print and
    reports lost or doubled tasks on one machine-readable last line.

A space not on the task ledger is not read-only.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent
_GTD_ADAPTER = LIB.parent / "modules" / "gtd" / "lib" / "org_workspace_adapter.py"
ADAPTER = _GTD_ADAPTER if _GTD_ADAPTER.exists() else (LIB / "org_workspace_adapter.py")
PROJECT = LIB / "ledger_project_org.py"
READONLY = LIB / "org_readonly.py"
SPACE_HOOK = LIB.parent / "hooks" / "space-pre-commit"
WRITER = "tester@testhost"
sys.path.insert(0, str(LIB))


def _run(*args, cwd=None):
    env = {**os.environ, "DATACORE_LEDGER_WRITER": WRITER}
    return subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True,
                          timeout=300, cwd=cwd, env=env)


def _adapter(*args):
    if not ADAPTER.exists():
        pytest.skip("gtd module org_workspace_adapter.py not installed")
    r = _run(ADAPTER, *args)
    return r, (json.loads(r.stdout) if r.stdout.strip().startswith("{") else {})


def _switched_space(tmp_path, name="9-trialspace", readonly_config=False):
    import taskledger
    space = tmp_path / name
    (space / ".datacore").mkdir(parents=True)
    (space / "org").mkdir()
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    (space / ".datacore" / "config.yaml").write_text(
        "space:\n  name: trialspace\n  type: team\n" + ("ledger:\n  org_lists: readonly\n" if readonly_config else ""))
    (space / "org" / "inbox.org").write_text("#+TITLE: Inbox\n")
    subprocess.run(["git", "init", "-q", "."], cwd=space, capture_output=True)
    led = taskledger.Ledger(space, WRITER)
    ids = [led.add("First task"), led.add("Second task")]
    r = _run(PROJECT, "--root", tmp_path, "--space", space.name)
    assert r.returncode == 0 and "printed by taskledger" in r.stdout, r.stdout + r.stderr
    return space, ids


def _task(space, tid):
    import taskledger
    return taskledger.state_of(space)[0].get(tid)


def _line_count(space):
    import taskledger
    return len(taskledger.load(space)[0])


def _hook_env(tmp_path):
    """The space hook looks for org_readonly.py under $HOME/Data first: point HOME away, so it runs this checkout's."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return {**os.environ, "HOME": str(home), "DATACORE_LEDGER_WRITER": WRITER}


def _hand_edit(path, old, new):
    """What an editor does after `chmod u+w`: replace the file's text."""
    os.chmod(path, 0o644)
    text = path.read_text()
    assert old in text, text
    path.write_text(text.replace(old, new, 1))


def _split(text):
    """(preamble, {title: block}) of a print; blocks end with a newline."""
    import re
    parts = re.split(r"(?m)^(?=\* )", text)
    blocks = {}
    for part in parts[1:]:
        title = part.splitlines()[0].split(" ", 2)[2]
        blocks[title] = part if part.endswith("\n") else part + "\n"
    return parts[0], blocks


# -- the setting -------------------------------------------------------------

def test_a_space_not_on_the_task_ledger_is_not_read_only(tmp_path):
    space = tmp_path / "1-plain"
    (space / ".datacore").mkdir(parents=True)
    import org_readonly
    assert org_readonly.enabled(space) is False
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    assert org_readonly.enabled(space) is True


def test_status_says_on_for_a_switched_space(tmp_path):
    space, _ = _switched_space(tmp_path)
    r = _run(READONLY, "status", "--space", space)
    assert r.returncode == 0 and "read-only lists ON" in r.stdout, r.stdout + r.stderr


def test_a_direct_write_to_the_read_only_list_is_refused_with_the_command(tmp_path):
    space, _ = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    from org_transaction import serialized, watch_file, write_org_text

    @serialized
    def scribble():
        watch_file(generated)
        write_org_text(generated, generated.read_text().replace("First task", "Scribbled"))

    with pytest.raises(PermissionError) as info:
        scribble()
    assert "org_workspace_adapter.py" in str(info.value)
    assert "First task" in generated.read_text()


# -- the adapter writes the task ledger, then prints -------------------------

def test_adapter_update_writes_the_ledger_and_prints_the_list(tmp_path):
    space, (first, _) = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    r, out = _adapter("update", "--file", generated, "--id", first, "--state", "NEXT",
                      "--scheduled", "2026-11-20")
    assert r.returncode == 0, r.stdout + r.stderr
    task = _task(space, first)
    assert task["state"] == "NEXT" and task["scheduled"] == "2026-11-20"
    text = generated.read_text()
    assert "* NEXT First task" in text and "SCHEDULED: <2026-11-20" in text
    assert out["observed"]["STATE"] == "NEXT"


def test_an_adapter_write_keeps_a_pending_hand_edit_to_another_task(tmp_path):
    """The print after the write reads the hand edit back first (6 December 2026); it used to be erased."""
    space, (first, second) = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    _hand_edit(generated, "TODO Second task", "WAITING Second task")
    r, _ = _adapter("update", "--file", generated, "--id", first, "--state", "NEXT")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _task(space, first)["state"] == "NEXT"
    assert _task(space, second)["state"] == "WAITING"


def test_adapter_complete_closes_in_the_ledger(tmp_path):
    space, (first, _) = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    r, _ = _adapter("complete", "--file", generated, "--id", first)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _task(space, first)["state"] == "DONE"
    assert "* DONE First task" in generated.read_text()


def test_adapter_add_into_the_read_only_list_creates_a_top_level_task(tmp_path):
    space, _ = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    r, out = _adapter("add", "--file", generated, "--allow-any-file", "--heading", "Third task",
                      "--state", "NEXT")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _task(space, out["id"])["title"] == "Third task"
    assert "\n* NEXT Third task" in generated.read_text()


# -- the editor hook ---------------------------------------------------------

def test_hook_says_nothing_to_do_on_the_ledgers_own_print(tmp_path):
    space, _ = _switched_space(tmp_path)
    r = _run(READONLY, "hook", "--space", space)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no hand edit" in r.stdout


def test_hook_turns_recognisable_edits_into_adapter_commands(tmp_path):
    space, (first, second) = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    _hand_edit(generated, "TODO First task", "DONE First task")
    _hand_edit(generated, "TODO Second task",
               "NEXT Second task\n  SCHEDULED: <2026-11-10 Tue> DEADLINE: <2026-11-12 Thu>")
    generated.write_text(generated.read_text().rstrip("\n") + "\n* TODO A new hand-typed task\n")
    before = _line_count(space)

    dry = _run(READONLY, "hook", "--space", space)
    assert dry.returncode == 2, dry.stdout + dry.stderr   # refusal for the new task
    assert _line_count(space) == before
    for needle in (f"update --file {generated} --id {first} --state DONE",
                   f"--id {second} --state NEXT",
                   "--scheduled 2026-11-10", "--deadline 2026-11-12",
                   "add --file", "A new hand-typed task"):
        assert needle in dry.stdout, (needle, dry.stdout)
    assert "inbox.org" in dry.stdout, "the refusal must suggest adding to the inbox"

    if not ADAPTER.exists():
        pytest.skip("gtd module org_workspace_adapter.py not installed")
    done = _run(READONLY, "hook", "--space", space, "--apply")
    assert done.returncode == 2, done.stdout + done.stderr  # the refusal stays; the state changes are applied
    assert _task(space, first)["state"] == "DONE"
    second_task = _task(space, second)
    assert second_task["state"] == "NEXT"
    assert second_task["scheduled"] == "2026-11-10" and second_task["deadline"] == "2026-11-12"
    import taskledger
    titles = [t["title"] for t in taskledger.state_of(space)[0].values()]
    assert "A new hand-typed task" not in titles, "new tasks go through the inbox, never straight into the ledger"
    clean = _run(READONLY, "hook", "--space", space)
    assert clean.returncode == 0, clean.stdout + clean.stderr


def test_hook_refuses_an_unrecognised_edit_saves_it_and_names_the_command(tmp_path):
    if not ADAPTER.exists():
        pytest.skip("gtd module org_workspace_adapter.py not installed")
    space, (first, second) = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    _hand_edit(generated, "TODO First task", "TODO First task, renamed")
    _hand_edit(generated, "TODO Second task", "NEXT Second task")
    edited = generated.read_text()

    r = _run(READONLY, "hook", "--space", space, "--apply")
    assert r.returncode == 2, r.stdout + r.stderr
    out = r.stdout + r.stderr
    assert "REFUSED" in out
    assert f"update --file {generated} --id {first} --heading" in out
    saved = [line.split("saved to ", 1)[1].split()[0] for line in out.splitlines() if "saved to " in line]
    assert saved, out
    assert Path(saved[0]).read_text() == edited, "the refused edit was not kept verbatim"
    # The recognisable part went through; the refused part did not reach the ledger.
    assert _task(space, second)["state"] == "NEXT"
    assert _task(space, first)["title"] == "First task"
    # The list is the ledger's print again.
    assert "First task, renamed" not in generated.read_text()


def test_hook_refuses_a_deleted_heading(tmp_path):
    space, (first, _) = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    os.chmod(generated, 0o644)
    pre, blocks = _split(generated.read_text())
    generated.write_text(pre + blocks["Second task"])
    r = _run(READONLY, "hook", "--space", space)
    assert r.returncode == 2, r.stdout + r.stderr
    assert f"--id {first} --state CANCELLED" in r.stdout


def test_a_ledger_change_after_the_print_is_not_a_hand_edit(tmp_path):
    """The list is compared with what the ledger printed when the file last changed: a task changed in the ledger
    after that (by another writer, before the next print) is a stale print, not an edit to undo."""
    import time
    import taskledger
    space, (first, _) = _switched_space(tmp_path)
    time.sleep(0.05)
    taskledger.Ledger(space, "other@elsewhere").set(first, state="WAITING")
    r = _run(READONLY, "hook", "--space", space)
    assert r.returncode == 0, r.stdout + r.stderr


def test_space_pre_commit_refuses_while_a_read_only_list_has_a_hand_edit(tmp_path):
    space, _ = _switched_space(tmp_path, readonly_config=True)
    generated = space / "org" / "next_actions.org"
    _hand_edit(generated, "TODO First task", "DONE First task")
    (space / "journal").mkdir()
    (space / "journal" / "note.md").write_text("x\n")
    subprocess.run(["git", "add", "journal/note.md"], cwd=space, check=True)
    r = subprocess.run(["sh", str(SPACE_HOOK)], cwd=space, capture_output=True, text=True, timeout=300,
                       env=_hook_env(tmp_path))
    assert r.returncode != 0, r.stdout + r.stderr
    assert "org_readonly.py hook" in r.stdout + r.stderr


def test_space_pre_commit_passes_on_the_ledgers_own_print(tmp_path):
    """9-practice carries `org_lists: readonly` and runs on the task ledger: an unedited print must not stop a
    commit (before the port, the hook compared the print with the old projection base and refused every commit)."""
    space, _ = _switched_space(tmp_path, readonly_config=True)
    (space / "journal").mkdir()
    (space / "journal" / "note.md").write_text("x\n")
    subprocess.run(["git", "add", "journal/note.md"], cwd=space, check=True)
    r = subprocess.run(["sh", str(SPACE_HOOK)], cwd=space, capture_output=True, text=True, timeout=300,
                       env=_hook_env(tmp_path))
    assert "READ-ONLY LIST EDITED BY HAND" not in r.stdout + r.stderr, r.stdout + r.stderr


# -- the trial checker -------------------------------------------------------

def test_trial_check_is_ok_when_the_list_matches_the_ledger(tmp_path):
    space, _ = _switched_space(tmp_path)
    r = _run(READONLY, "trial-check", "--space", space)
    assert r.returncode == 0, r.stdout + r.stderr
    last = r.stdout.strip().splitlines()[-1]
    assert last.startswith("OK 9-trialspace 2 task(s), 0 lost, 0 doubled"), last


def test_trial_check_reports_a_lost_and_a_doubled_task(tmp_path):
    space, (first, second) = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    os.chmod(generated, 0o644)
    pre, blocks = _split(generated.read_text())
    generated.write_text(pre + blocks["Second task"] + "\n" + blocks["Second task"])
    r = _run(READONLY, "trial-check", "--space", space)
    assert r.returncode == 1, r.stdout + r.stderr
    last = r.stdout.strip().splitlines()[-1]
    assert last.startswith("FAIL 9-trialspace"), last
    assert "1 lost" in last and "1 doubled" in last, last
    assert first in r.stdout and second in r.stdout
