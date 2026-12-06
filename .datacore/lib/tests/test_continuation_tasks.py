"""Tests for continuation_tasks.py -- what /continue reads when it resumes.

The task ledger is where tasks live (DIP-0034); org/next_actions.org is only
its print and is absent on a host whose hourly cycle has not run. So the
search reads the ledger first and the inbox files second, and never depends
on the print existing.
"""

import json
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).parent.parent
sys.path.insert(0, str(LIB))
import taskledger  # noqa: E402

SCRIPT = LIB / "continuation_tasks.py"
WRITER = "tester@testhost"


def _space(tmp_path):
    space = tmp_path / "5-plur"
    (space / "org").mkdir(parents=True)
    (space / ".datacore").mkdir()
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    led = taskledger.Ledger(space, WRITER)
    led.append("create", "open-1", {"title": "Continue: GitHub App plan", "tags": ["continuation"],
                                    "state": "TODO", "scheduled": "2026-10-23",
                                    "properties": {"BOOTSTRAP": "Read the plan."}})
    led.append("create", "done-1", {"title": "Continue: old release", "tags": ["continuation"], "state": "TODO"})
    led.set("done-1", state="DONE")
    led.append("create", "plain-1", {"title": "Not a continuation", "state": "TODO"})
    (space / "org" / "inbox.org").write_text(
        "* TODO Continue: saved a minute ago, not filed yet :continuation:\n"
        "  :PROPERTIES:\n  :ID: inbox-1\n  :BOOTSTRAP: Next step.\n  :END:\n"
        "* TODO Continue: already filed :continuation:\n"
        "  :PROPERTIES:\n  :ID: open-1\n  :END:\n"
        "* TODO Buy milk\n"
    )
    return space


def _run(tmp_path, *args):
    r = subprocess.run([sys.executable, str(SCRIPT), "--root", str(tmp_path), "--json", *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_ledger_first_then_inbox_without_a_print(tmp_path):
    space = _space(tmp_path)
    assert not (space / "org" / "next_actions.org").exists()
    found = _run(tmp_path)
    assert [(t["id"], t["source"]) for t in found] == [("open-1", "ledger"), ("inbox-1", "inbox")]
    assert found[0]["space"] == "5-plur"
    assert found[0]["scheduled"] == "2026-10-23"
    assert found[0]["bootstrap"] == "Read the plan."
    assert found[1]["bootstrap"] == "Next step."


def test_search_term_filters_both_sources(tmp_path):
    _space(tmp_path)
    assert [t["id"] for t in _run(tmp_path, "github")] == ["open-1"]
    assert [t["id"] for t in _run(tmp_path, "minute ago")] == ["inbox-1"]


def test_a_space_not_on_the_task_ledger_has_no_ledger_tasks(tmp_path):
    space = _space(tmp_path)
    (space / ".datacore" / "ledger-phase").unlink()
    assert [(t["id"], t["source"]) for t in _run(tmp_path)] == [("inbox-1", "inbox"), ("open-1", "inbox")]
