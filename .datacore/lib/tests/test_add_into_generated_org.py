"""A task added to a switched space's printed next_actions.org goes through the task ledger.

Incident (nightshift, 2026-09-23 .. 09-27): a writer added a task straight into
the system space's generated org/next_actions.org with `org_workspace_adapter add
--allow-any-file`. The adapter wrote the heading in its own layout beside the
ledger, and the space could not be printed again until a person reconciled it.

The printed list is the ledger's view. A task created there must be created in
the task ledger and the list printed again from it, so the file is the ledger's
own print by construction. A clarified capture moved INTO the list is admitted
the same way (owner, fleet console 2026-10-30).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent
ADAPTER = LIB / "org_workspace_adapter.py"
PROJECT = LIB / "ledger_project_org.py"
WRITER = "tester@testhost"
sys.path.insert(0, str(LIB))
import taskledger  # noqa: E402


def _run(*args):
    env = {**os.environ, "DATACORE_LEDGER_WRITER": WRITER}
    return subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True, timeout=180, env=env)


def _switched_space(tmp_path):
    space = tmp_path / "5-testspace"
    (space / ".datacore").mkdir(parents=True)
    (space / "org").mkdir()
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    (space / "org" / "inbox.org").write_text("#+TITLE: Inbox\n")
    subprocess.run(["git", "init", "-q", "."], cwd=space, capture_output=True)
    taskledger.Ledger(space, WRITER).add("Existing task")
    r = _run(PROJECT, "--root", tmp_path, "--space", space.name)
    assert r.returncode == 0 and "printed by taskledger" in r.stdout, r.stdout + r.stderr
    return space


def _project(tmp_path, space):
    return _run(PROJECT, "--root", tmp_path, "--space", space.name)


def _prints_clean(tmp_path, space):
    generated = space / "org" / "next_actions.org"
    before = generated.read_text()
    r = _project(tmp_path, space)
    assert r.returncode == 0, r.stdout + r.stderr
    assert generated.read_text() == before


def test_add_into_the_printed_list_survives_a_concurrent_ledger_edit(tmp_path):
    space = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"

    r = _run(ADAPTER, "add", "--file", generated, "--allow-any-file",
             "--heading", "job-verify: some-job is failing on some-host (3 runs since 2026-09-23)",
             "--state", "TODO", "--tags", "datacore,ops,job_verify", "--priority", "B",
             "--property", "SURFACE=some-host", "--property", "JOB=some-job",
             "--body", "Recurring failure")
    assert r.returncode == 0, r.stdout + r.stderr
    tid = json.loads(r.stdout)["id"]

    # Another host changes the task in the ledger before this host prints.
    taskledger.Ledger(space, "other@otherhost").set(tid, state="WAITING")

    r = _project(tmp_path, space)
    assert r.returncode == 0, r.stdout + r.stderr
    text = generated.read_text()
    assert tid in text
    assert "WAITING [#B] job-verify: some-job" in text, text


def test_add_into_the_printed_list_leaves_exactly_the_print(tmp_path):
    space = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"

    r = _run(ADAPTER, "add", "--file", generated, "--allow-any-file",
             "--heading", "A clarified next action", "--state", "NEXT", "--property", "SURFACE=core")
    assert r.returncode == 0, r.stdout + r.stderr
    tid = json.loads(r.stdout)["id"]
    after_add = generated.read_text()

    # No parent was asked for: a printed list has no sections, so the task is
    # top level -- not nested under whatever task happens to come first.
    assert "\n* NEXT A clarified next action" in after_add, after_add
    _prints_clean(tmp_path, space)
    assert generated.read_text() == after_add
    assert taskledger.state_of(space)[0][tid]["properties"] == {"SURFACE": "core"}


def test_a_captured_task_moved_into_the_printed_list_leaves_the_inbox(tmp_path):
    space = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    inbox = space / "org" / "inbox.org"
    tid = json.loads(_run(ADAPTER, "add", "--file", inbox, "--heading", "Captured, now clarified").stdout)["id"]

    r = _run(ADAPTER, "move", "--from", inbox, "--to", generated, "--id", tid)
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout)["moved"] is True
    assert tid not in inbox.read_text()
    assert generated.read_text().count(tid) == 1
    assert taskledger.state_of(space)[0][tid]["title"] == "Captured, now clarified"
    _prints_clean(tmp_path, space)


def test_a_hand_written_capture_is_created_in_the_ledger_when_moved(tmp_path):
    space = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    inbox = space / "org" / "inbox.org"
    # Written by hand (or by a mail writer), and nested under the inbox's own section heading.
    inbox.write_text(inbox.read_text() + "* Inbox\n:PROPERTIES:\n:ID: inbox-section\n:END:\n"
                     "** TODO Email the auditor\n:PROPERTIES:\n:ID: hand-1\n:CREATED: [2026-10-29 Thu 09:00]\n:END:\n")

    r = _run(ADAPTER, "move", "--from", inbox, "--to", generated, "--id", "hand-1")
    assert r.returncode == 0, r.stdout + r.stderr
    task = taskledger.state_of(space)[0]["hand-1"]
    assert task["state"] == "TODO"
    assert task.get("parent") is None  # not nested under the inbox section
    assert "hand-1" not in inbox.read_text() and "Inbox" in inbox.read_text()
    assert "\n* TODO Email the auditor" in generated.read_text()
    _prints_clean(tmp_path, space)


def test_a_capture_already_closed_in_the_ledger_stays_in_the_inbox(tmp_path):
    space = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    inbox = space / "org" / "inbox.org"
    led = taskledger.Ledger(space, "other@otherhost")
    led.append("create", "handled-1", {"title": "Already handled", "state": "DONE"})
    inbox.write_text(inbox.read_text() + "* TODO Already handled\n:PROPERTIES:\n:ID: handled-1\n:END:\n")
    before = (inbox.read_text(), generated.read_text())

    r = _run(ADAPTER, "move", "--from", inbox, "--to", generated, "--id", "handled-1")
    assert r.returncode != 0
    assert "closed" in json.loads(r.stdout)["error"]
    assert (inbox.read_text(), generated.read_text()) == before


def test_a_move_out_of_the_printed_list_is_still_refused(tmp_path):
    space = _switched_space(tmp_path)
    generated = space / "org" / "next_actions.org"
    tid = next(iter(taskledger.state_of(space)[0]))
    before = generated.read_text()

    r = _run(ADAPTER, "move", "--from", generated, "--to", space / "org" / "someday.org", "--id", tid)
    assert r.returncode != 0
    assert "printed from the task ledger" in json.loads(r.stdout)["error"]
    assert generated.read_text() == before
