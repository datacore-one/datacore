"""P0-4: recurring failures use the inbox capture point, never a generated task file.

Drive the current jobcheck CLI and inspect durable state. An existing projected
next_actions.org must remain byte-identical; the repair ID must reach inbox.org.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_repair import JobInstall

NEXT = "* Operations\n** TODO an existing projected task\n:PROPERTIES:\n:ID: p04-existing\n:END:\n"


def _file_failure(tmp_path):
    i = JobInstall(tmp_path)
    org = i.space / "org"
    (org / "next_actions.org").write_text(NEXT)
    (org / "inbox.org").write_text("#+TITLE: Inbox\n")
    result = i.verify()
    assert result.returncode == 1, result.stdout + result.stderr
    task = i.repair()
    assert task["job"] == "fixture-job" and task["id"], task
    return org, task


def test_a_recurring_failure_is_filed_into_the_inbox_not_the_generated_file(tmp_path):
    org, task = _file_failure(tmp_path)
    assert (org / "next_actions.org").read_bytes() == NEXT.encode(), "jobcheck wrote a generated file"
    inbox = (org / "inbox.org").read_text()
    assert "fixture-job" in inbox and task["id"] in inbox, f"repair bypassed capture point: {inbox!r}"


def test_the_adapter_is_never_asked_to_bypass_the_capture_point(tmp_path):
    # Judge the durable effect rather than an obsolete adapter subprocess shape.
    org, task = _file_failure(tmp_path)
    assert (org / "next_actions.org").read_bytes() == NEXT.encode()
    assert task["id"] in (org / "inbox.org").read_text(), "the repair never passed through inbox.org"
