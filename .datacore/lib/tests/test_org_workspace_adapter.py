"""Tests for org_workspace_adapter.py enhancements — move, show, update, enhanced add."""

import json
import subprocess
import sys
import shutil
from pathlib import Path

import pytest

ADAPTER = Path(__file__).parent.parent / "org_workspace_adapter.py"
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def work_dir(tmp_path):
    """Copy fixtures to a temp dir for mutation tests."""
    shutil.copy(FIXTURES / "inbox.org", tmp_path / "inbox.org")
    shutil.copy(FIXTURES / "next_actions.org", tmp_path / "next_actions.org")
    return tmp_path


def run_adapter(*args):
    """Exit code and JSON body must agree. This helper used to assert exit 0
    for every call -- including the not-found and refused cases -- which
    enshrined the defect where an error result exited 0 and a caller trusting
    the exit code believed a refused write had happened."""
    result = subprocess.run(
        [sys.executable, str(ADAPTER)] + list(args),
        capture_output=True, text=True,
    )
    body = json.loads(result.stdout)
    if isinstance(body, dict) and body.get("error"):
        assert result.returncode != 0, f"error result exited 0: {body}"
    else:
        assert result.returncode == 0, f"Adapter failed: {result.stderr}"
    return body


class TestAddEnhanced:
    def test_add_with_body(self, work_dir):
        result = run_adapter(
            "add", "--allow-any-file", "--file", str(work_dir / "next_actions.org"),
            "--heading", "Test task with body",
            "--body", "This is the body text.\nSecond line.",
        )
        assert result["added"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert "This is the body text." in content
        assert "Second line." in content

    def test_add_with_properties(self, work_dir):
        result = run_adapter(
            "add", "--allow-any-file", "--file", str(work_dir / "next_actions.org"),
            "--heading", "Task with context",
            "--property", "CONTEXT=Demo recorded",
            "--property", "EFFORT=0:30",
        )
        assert result["added"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert ":CONTEXT: Demo recorded" in content
        assert ":EFFORT: 0:30" in content

    def test_add_with_parent(self, work_dir):
        result = run_adapter(
            "add", "--allow-any-file", "--file", str(work_dir / "next_actions.org"),
            "--heading", "Child of AI Queue",
            "--parent", "AI Queue",
        )
        assert result["added"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert "** TODO Child of AI Queue" in content

    def test_add_with_parent_by_id(self, work_dir):
        result = run_adapter(
            "add", "--allow-any-file", "--file", str(work_dir / "next_actions.org"),
            "--heading", "Child by ID",
            "--parent-id", "fds-001",
        )
        assert result["added"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert "**** TODO Child by ID" in content


class TestMove:
    def test_move_by_id(self, work_dir):
        result = run_adapter(
            "move",
            "--from", str(work_dir / "inbox.org"),
            "--to", str(work_dir / "next_actions.org"),
            "--id", "inbox-001",
        )
        assert result["moved"] is True
        assert result["id"] == "inbox-001"
        inbox = (work_dir / "inbox.org").read_text()
        assert "inbox-001" not in inbox
        na = (work_dir / "next_actions.org").read_text()
        assert "inbox-001" in na
        assert "Simple inbox item" in na

    def test_move_by_title(self, work_dir):
        result = run_adapter(
            "move",
            "--from", str(work_dir / "inbox.org"),
            "--to", str(work_dir / "next_actions.org"),
            "--title", "Rich inbox",
        )
        assert result["moved"] is True
        na = (work_dir / "next_actions.org").read_text()
        assert ":CONTEXT: Demo is recorded and working." in na
        assert "review for secrets" in na

    def test_move_with_parent(self, work_dir):
        result = run_adapter(
            "move",
            "--from", str(work_dir / "inbox.org"),
            "--to", str(work_dir / "next_actions.org"),
            "--id", "inbox-001",
            "--parent", "AI Queue",
        )
        assert result["moved"] is True
        na = (work_dir / "next_actions.org").read_text()
        assert "** TODO Simple inbox item" in na

    def test_move_not_found(self, work_dir):
        result = run_adapter(
            "move",
            "--from", str(work_dir / "inbox.org"),
            "--to", str(work_dir / "next_actions.org"),
            "--id", "nonexistent-id",
        )
        assert "error" in result


class TestShow:
    def test_show_by_id(self, work_dir):
        result = run_adapter(
            "show", "--file", str(work_dir / "inbox.org"),
            "--id", "inbox-002",
        )
        assert result["heading"] == "Rich inbox item"
        assert result["state"] == "TODO"
        assert result["properties"]["CONTEXT"] == "Demo is recorded and working."
        assert "review for secrets" in result["body"]

    def test_show_by_title(self, work_dir):
        result = run_adapter(
            "show", "--file", str(work_dir / "inbox.org"),
            "--title", "Simple inbox",
        )
        assert result["heading"] == "Simple inbox item"
        assert "Body of simple item" in result["body"]

    def test_show_not_found(self, work_dir):
        result = run_adapter(
            "show", "--file", str(work_dir / "inbox.org"),
            "--id", "nonexistent",
        )
        assert "error" in result


class TestUpdate:
    def test_update_scheduled(self, work_dir):
        result = run_adapter(
            "update", "--file", str(work_dir / "next_actions.org"),
            "--id", "fds-001",
            "--scheduled", "2026-05-01",
        )
        assert result["updated"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert "SCHEDULED: <2026-05-01 Fri>" in content

    def test_update_property(self, work_dir):
        result = run_adapter(
            "update", "--file", str(work_dir / "next_actions.org"),
            "--id", "fds-001",
            "--property", "EFFORT=2:00",
        )
        assert result["updated"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert ":EFFORT: 2:00" in content

    def test_update_tags(self, work_dir):
        result = run_adapter(
            "update", "--file", str(work_dir / "next_actions.org"),
            "--id", "fds-001",
            "--tags", ":AI:research:",
        )
        assert result["updated"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert ":AI:research:" in content

    def test_update_state(self, work_dir):
        result = run_adapter(
            "update", "--file", str(work_dir / "next_actions.org"),
            "--id", "fds-001",
            "--state", "NEXT",
        )
        assert result["updated"] is True
        content = (work_dir / "next_actions.org").read_text()
        assert "NEXT" in content

    def test_update_not_found(self, work_dir):
        result = run_adapter(
            "update", "--file", str(work_dir / "next_actions.org"),
            "--id", "nonexistent",
            "--state", "DONE",
        )
        assert "error" in result


class TestInboxProcessing:
    """End-to-end: process inbox items like GTD triage."""

    def test_full_inbox_to_next_actions_flow(self, work_dir):
        result = run_adapter(
            "move",
            "--from", str(work_dir / "inbox.org"),
            "--to", str(work_dir / "next_actions.org"),
            "--id", "inbox-002",
            "--parent", "AI Queue",
        )
        assert result["moved"] is True

        result = run_adapter(
            "update", "--file", str(work_dir / "next_actions.org"),
            "--id", "inbox-002",
            "--scheduled", "2026-04-23",
        )
        assert result["updated"] is True

        result = run_adapter(
            "show", "--file", str(work_dir / "next_actions.org"),
            "--id", "inbox-002",
        )
        assert result["heading"] == "Rich inbox item"
        assert result["properties"]["CONTEXT"] == "Demo is recorded and working."
        assert result["scheduled"] == "2026-04-23"
        assert "review for secrets" in result["body"]

        inbox = (work_dir / "inbox.org").read_text()
        assert "inbox-002" not in inbox

    def test_add_new_task_with_full_context(self, work_dir):
        result = run_adapter(
            "add", "--allow-any-file", "--file", str(work_dir / "next_actions.org"),
            "--heading", "Post video on X",
            "--priority", "C",
            "--tags", ":fds:comms:",
            "--scheduled", "2026-04-20",
            "--parent", "AI Queue",
            "--body", "Tag @jssr. Share with Tether contact via DM.",
            "--property", "CONTEXT=Strategy from engram",
        )
        assert result["added"] is True

        result = run_adapter(
            "show", "--file", str(work_dir / "next_actions.org"),
            "--id", result["id"],
        )
        assert result["properties"]["CONTEXT"] == "Strategy from engram"
        assert "Tag @jssr" in result["body"]


class TestV2LedgerWrite:
    @pytest.fixture
    def work_dir(self, tmp_path):
        org = tmp_path / '9-fixture/org'
        org.mkdir(parents=True)
        shutil.copy(FIXTURES / 'inbox.org', org / 'inbox.org')
        return org

    """DIP-0046 C4b: the adapter is the v2 write path for BOTH connectors."""

    def test_new_tasks_are_refused_outside_inbox(self, work_dir):
        """The hard rule, enforced where every writer passes through.

        The MCP already targeted inbox.org by itself, but nothing stopped a
        direct --file at next_actions.org — and that is exactly what happened
        when three recovered tasks were restored on 2026-08-12. A rule only the
        well-behaved callers follow is a convention, not a rule.
        """
        result = run_adapter("add", "--file", str(work_dir / "next_actions.org"),
                             "--heading", "should be refused")
        assert "error" in result
        assert "inbox.org" in result["error"]

    def test_subtasks_are_exempt(self, work_dir):
        """Attaching a subtask is not capture; forcing it to inbox orphans it."""
        parent = run_adapter("add", "--file", str(work_dir / "inbox.org"),
                             "--heading", "Parent task")
        assert parent.get("added") is True
        child = run_adapter("add", "--file", str(work_dir / "next_actions.org"),
                            "--heading", "Child task", "--parent-id", parent["id"])
        assert "error" not in child or "inbox.org" not in child.get("error", "")

    def test_an_inbox_add_in_a_switched_space_stays_text(self, work_dir, monkeypatch):
        """In a space on the task ledger inbox.org is the capture point, text until it is filed: nothing reaches
        the ledger from an add there."""
        (work_dir.parent / ".datacore").mkdir(parents=True, exist_ok=True)
        (work_dir.parent / ".datacore" / "ledger-phase").write_text("taskledger\n")
        result = run_adapter("add", "--file", str(work_dir / "inbox.org"), "--heading", "Captured task")
        assert result.get("added") is True and result["ledger_actor"] is None
        assert not (work_dir.parent / "ledger").exists()


def _switched_space(tmp_path, monkeypatch):
    space = tmp_path / "5-testspace"
    (space / ".datacore").mkdir(parents=True)
    (space / "org").mkdir(parents=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    (space / "org" / "inbox.org").write_text("#+TITLE: Inbox\n")
    subprocess.run(["git", "init", "-q", "."], cwd=space, capture_output=True)
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", "testactor@host")
    sys.path.insert(0, str(ADAPTER.parent))
    from ledger_project_org import project_space
    project_space(space)  # the list is printed (empty) before anything is added to it
    return space


def _task(space, tid):
    sys.path.insert(0, str(ADAPTER.parent))
    import taskledger
    return taskledger.state_of(space)[0].get(tid)


def test_an_add_into_the_printed_list_carries_the_drawer_into_the_task_ledger(tmp_path, monkeypatch):
    """The list is printed from the task ledger; a task created with SURFACE and DONE_WHEN must come back with
    them."""
    space = _switched_space(tmp_path, monkeypatch)
    result = run_adapter("add", "--file", str(space / "org" / "next_actions.org"), "--allow-any-file",
                         "--heading", "Drawer-bound task", "--priority", "A",
                         "--property", "SURFACE=2-datacore", "--property", "DONE_WHEN=the file exists")
    assert result.get("added") is True
    task = _task(space, result["id"])
    assert task["properties"] == {"SURFACE": "2-datacore", "DONE_WHEN": "the file exists"}
    assert task["priority"] == "A" and task["title"] == "Drawer-bound task"


def test_refused_add_exits_nonzero(tmp_path):
    """The refusal used to exit 0 with an error JSON. A caller checking the
    exit code -- the ventures cadence runner did -- saw success and wrote
    nothing for 59 runs. Exit code and JSON must agree."""
    target = tmp_path / "next_actions.org"
    target.write_text("#+TITLE: t\n")
    result = subprocess.run(
        [sys.executable, str(ADAPTER), "add", "--file", str(target),
         "--heading", "captured in the wrong place", "--state", "TODO"],
        capture_output=True, text=True, timeout=30)
    assert result.returncode != 0, result.stdout
    assert "error" in json.loads(result.stdout)
    assert target.read_text() == "#+TITLE: t\n", "refused write must not touch the file"


def test_exception_result_exits_nonzero(tmp_path):
    missing = tmp_path / "does-not-exist.org"
    result = subprocess.run(
        [sys.executable, str(ADAPTER), "list", "--file", str(missing)],
        capture_output=True, text=True, timeout=30)
    body = json.loads(result.stdout) if result.stdout.strip() else {}
    if body.get("error"):
        assert result.returncode != 0


class TestEveryMutationReachesTheLedger:
    """add/update/complete on a printed list must all reach the task ledger. 2026-09-09: only `add` did, so
    every state change and property edit an agent made lived only in the org file and the next print erased it.

    These assertions read the ledger FROM DISK. They never trust the adapter's own return value.
    """

    def test_add_update_and_complete_all_reach_the_ledger(self, tmp_path, monkeypatch):
        space = _switched_space(tmp_path, monkeypatch)
        org = str(space / "org" / "next_actions.org")

        added = run_adapter("add", "--file", org, "--allow-any-file",
                            "--heading", "A task the ledger should hear about",
                            "--state", "TODO", "--property", "SURFACE=core")
        tid = added["id"]
        assert _task(space, tid)["title"] == "A task the ledger should hear about"

        run_adapter("update", "--file", org, "--id", tid, "--property", "CONTEXT=why this task exists")
        assert _task(space, tid)["properties"].get("CONTEXT") == "why this task exists", \
            "update reached the org file but not the ledger"

        run_adapter("complete", "--file", org, "--id", tid)
        assert _task(space, tid)["state"] == "DONE", "complete did not reach the ledger"


class TestWritesSurviveAProjectionRebuild:
    """datacore#173's third ask: write, print the list again, assert. Only printing again proves the write is
    still there tomorrow morning -- which is exactly what five writes on 2026-09-08 were not."""

    def test_an_update_survives_printing_next_actions_again(self, tmp_path, monkeypatch):
        space = _switched_space(tmp_path, monkeypatch)
        org = str(space / "org" / "next_actions.org")

        tid = run_adapter("add", "--file", org, "--allow-any-file",
                          "--heading", "A task whose schedule must survive the night",
                          "--state", "NEXT", "--property", "SURFACE=core")["id"]
        run_adapter("update", "--file", org, "--id", tid,
                    "--property", "DONE_WHEN=the print still says so")

        proj = ADAPTER.parent / "ledger_project_org.py"
        r = subprocess.run([sys.executable, str(proj), "--space", space.name, "--root", str(tmp_path)],
                           capture_output=True, text=True, timeout=180)
        assert r.returncode == 0, f"printing failed: {r.stdout}{r.stderr}"

        rendered = (space / "org" / "next_actions.org").read_text()
        assert tid in rendered, "the task did not survive the print"
        assert "the print still says so" in rendered, (
            "DONE_WHEN was written, reported, and then erased by the print -- the exact 2026-09-08 failure")
