"""Restored promise through real current callers and isolated persisted state."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import LIB


def test_published_recovery_commands_repair_a_broken_writer(tmp_path):
    from _promise_sync import pair, sync

    i, a, b = pair(tmp_path)
    tid = i.add(a)
    sync(i, a)
    sync(i, b)
    path = next((a / "ledger").glob("*.jsonl"))
    text = path.read_text()
    path.write_text(text.replace("Write the report", "Damaged report"))
    assert (
        i.ledger(a, "check", check=False).returncode != 0
        or i.state(a)[0][tid]["title"] == "Damaged report"
    )
    runbook = (LIB.parent / "docs/recovery.md").read_text()
    assert "taskledger.py --space ~/Data/<space> cycle" in runbook
    # Substitute only documented path placeholders; run the documented command.
    p = i.ledger(a, "cycle", check=False)
    assert p.returncode in (0, 1), p.stdout + p.stderr
    # cycle may return 1 to report the damage it repaired. The decisive result
    # is the recovered content and a fresh independent check, not that status.
    assert i.state(a)[0][tid]["title"] == "Write the report", (
        "runbook cycle did not restore the published record"
    )
    i.ledger(a, "check")


def test_stranded_branch_recovery_program_is_runnable_as_documented(tmp_path):
    from _promise_sync import pair

    i, s, replica = pair(tmp_path)
    i.git(s, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    i.git(s, "checkout", "-qb", "nightshift/run-fixture")
    (s / "delivered.md").write_text("Recovered work")
    i.git(s, "add", "delivered.md")
    i.git(s, "commit", "-qm", "fixture deliverable", "--", "delivered.md")
    i.git(s, "checkout", "main")
    p = i.process(
        [sys.executable, LIB / "nightshift_recover_stranded.py", i.root], check=False
    )
    assert p.returncode == 0, p.stdout + p.stderr
    assert "WOULD land 1 new file" in p.stdout, p.stdout
    assert not (s / "delivered.md").exists(), "dry-run changed the working tree"
    p = i.process(
        [sys.executable, LIB / "nightshift_recover_stranded.py", i.root, "--execute"],
        check=False,
    )
    assert p.returncode == 0, p.stdout + p.stderr
    assert (s / "delivered.md").read_text() == "Recovered work"
    i.git(replica, "pull", "--ff-only")
    assert (replica / "delivered.md").read_text() == "Recovered work", (
        "recovered result did not reach the shared default branch"
    )
    assert not i.git(s, "status", "--porcelain").stdout
