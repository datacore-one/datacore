"""Restored promise through real current callers and isolated persisted state."""

import sys
import re
import subprocess
import shlex
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import LIB
import pytest

SITUATIONS = {
    "stale log": r"stale\s+log|rewound\s+log|StaleLogError|seq(?:uence)?[- ]hwm",
    "edit conflict": r"edit\s+conflict|concurrent\s+edit",
    "forked log": r"fork(?:ed)?\s+(?:log|ledger)|ledger\s+fork",
    "stranded run branch": r"stranded\s+(?:run\s+)?branch",
    "bad event on origin": r"bad\s+event|void(?:ing)?\s+an?\s+event|bad\s+record",
    "lost signing key": r"(?:lost|rotat\w*)\s+(?:the\s+)?(?:signing\s+)?key|key\s+rotation",
    "phase-1 rollback": r"phase[- ]?1\s+(?:rollback|deactivat\w*)|roll\s*back\s+phase",
}


def documented_command(i, space, fragment):
    text = (LIB.parent / "docs/recovery.md").read_text()
    commands = [line.strip() for block in re.findall(r"```(?:bash|sh)\n(.*?)```", text, re.S)
                for line in block.splitlines() if line.strip().endswith(fragment)]
    assert len(commands) == 1, commands
    command = commands[0].replace("~/Data/<space>", str(space)).replace("~/Data", str(i.root))
    return shlex.split(command)


@pytest.mark.parametrize("situation", sorted(SITUATIONS))
def test_retained_recovery_catalogue_has_written_procedures(situation):
    root = Path(__file__).resolve().parents[3]
    tracked = subprocess.run(["git", "-C", str(root), "ls-files", "*.md"],
                             check=True, text=True, capture_output=True).stdout.splitlines()
    pages = [root / p for p in tracked if not re.match(r"\d+-", p)
             and not p.startswith((".datacore/4-archive/", ".datacore/secrets/"))
             and (root / p).is_file() and not (root / p).is_symlink()]
    assert len(pages) > 20, "documentation search did not cover the installed public repository"
    heading = re.compile(r"^(#{1,6})\s+.*(?:" + SITUATIONS[situation] + r").*$", re.I | re.M)
    for page in pages:
        text = page.read_text()
        for match in heading.finditer(text):
            end = re.compile(r"^#{1,%d}\s" % len(match[1]), re.M).search(text, match.end())
            section = text[match.end():end.start() if end else len(text)]
            if re.search(r"```(?:bash|sh|shell)?\n\S", section):
                return
    pytest.fail(f"no written procedure for retained recovery situation: {situation}")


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
    # Substitute only documented path placeholders; run the documented command.
    p = i.process(documented_command(i, a, "<space> cycle"), check=False)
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
    p = i.process(documented_command(i, s, "nightshift_recover_stranded.py ~/Data"), check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "WOULD land 1 new file" in p.stdout, p.stdout
    assert not (s / "delivered.md").exists(), "dry-run changed the working tree"
    p = i.process(documented_command(i, s, "nightshift_recover_stranded.py ~/Data --execute"), check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert (s / "delivered.md").read_text() == "Recovered work"
    i.git(replica, "pull", "--ff-only")
    assert (replica / "delivered.md").read_text() == "Recovered work", (
        "recovered result did not reach the shared default branch"
    )
    assert not i.git(s, "status", "--porcelain").stdout
