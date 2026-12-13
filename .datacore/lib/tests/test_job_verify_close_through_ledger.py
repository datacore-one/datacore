"""job_verify closes its repair task through the task ledger, never by editing
the printed next_actions.org of a switched space.

Live case (2026-10-01, the box): `_close_task` ran `org_workspace_adapter.py
complete` on the generated file, an inbox guard then restored its earlier copy,
and the file said TODO while the ledger said DONE. Closed through the ledger,
the file is untouched: a file revert is no edit at all, and the next print
shows the task DONE. The adapter path stays only where no ledger exists.
"""
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))

import job_verify  # noqa: E402
import taskledger  # noqa: E402
from ledger_project_org import project_space  # noqa: E402

TID = "fcd15291-bebe-48aa-a9fd-56379d005f27"
WRITER = "jv-tester@host"


def _switched_space(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("DATACORE_LEDGER_WRITER", WRITER)
    space = tmp_path / "2-datacore"
    (space / "org").mkdir(parents=True)
    (space / ".datacore").mkdir()
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n")
    led = taskledger.Ledger(space, "owner@host")
    led.append("create", "other-task", {"title": "An unrelated open task", "state": "TODO"})
    led.append("create", TID, {"title": "job-verify: box-cycle is failing on box", "state": "TODO",
                               "tags": ["datacore", "ops", "job_verify"]})
    project_space(space)
    (space / "org" / "inbox.org").write_text("#+TITLE: Inbox\n")
    return space


def _heading(text: str, tid: str) -> str:
    lines = text.splitlines()
    k = next(i for i, l in enumerate(lines) if tid in l and ":ID:" in l)
    return next(lines[i] for i in range(k, -1, -1) if lines[i].startswith("*"))


def test_a_closed_repair_task_survives_a_file_revert_and_prints_done(tmp_path, monkeypatch):
    space = _switched_space(tmp_path, monkeypatch)
    na = space / "org" / "next_actions.org"
    monkeypatch.setattr(job_verify, "TASK_FILE", str(na))
    snapshot = na.read_text()

    assert job_verify._close_task(TID) is True

    state = taskledger.state_of(space)[0]
    assert state[TID]["state"] == "DONE"
    assert state["other-task"]["state"] == "TODO"
    assert na.read_text() == snapshot, "the printed file is the printer's, not job_verify's"

    project_space(space)
    assert _heading(na.read_text(), TID).split()[1] == "DONE", na.read_text()
    assert _heading(na.read_text(), "other-task").split()[1] == "TODO"


def test_closing_twice_is_harmless(tmp_path, monkeypatch):
    space = _switched_space(tmp_path, monkeypatch)
    monkeypatch.setattr(job_verify, "TASK_FILE", str(space / "org" / "next_actions.org"))
    assert job_verify._close_task(TID) is True
    n = len(taskledger.load(space)[0])
    assert job_verify._close_task(TID) is True
    assert len(taskledger.load(space)[0]) == n, "an already-closed task gets no second line"


def test_a_capture_not_yet_in_the_ledger_is_closed_in_the_inbox(tmp_path, monkeypatch):
    space = _switched_space(tmp_path, monkeypatch)
    (space / "org" / "inbox.org").write_text(
        "* TODO job-verify: y is failing\n:PROPERTIES:\n:ID: inbox-only\n:END:\n")
    monkeypatch.setattr(job_verify, "TASK_FILE", str(space / "org" / "next_actions.org"))
    assert job_verify._close_task("inbox-only") is True
    assert _heading((space / "org" / "inbox.org").read_text(), "inbox-only").split()[1] == "DONE"


def test_without_a_ledger_the_task_is_still_closed_in_the_file(tmp_path, monkeypatch):
    org = tmp_path / "0-personal" / "org"
    org.mkdir(parents=True)
    na = org / "next_actions.org"
    na.write_text(f"* Work\n** TODO job-verify: x is failing\n:PROPERTIES:\n:ID: {TID}\n:END:\n")
    monkeypatch.setattr(job_verify, "TASK_FILE", str(na))
    assert job_verify._close_task(TID) is True
    assert _heading(na.read_text(), TID).split()[1] == "DONE", na.read_text()
