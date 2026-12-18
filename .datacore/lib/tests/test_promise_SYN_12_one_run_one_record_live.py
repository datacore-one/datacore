"""Real local Git transport and current sync caller; no network or internal mocks."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync
import pytest


@pytest.mark.parametrize("work", [False, True])
def test_bookkeeping_commits_and_pending_writes_do_not_bury_changes(tmp_path, work):
    i, a, b = pair(tmp_path)
    if work:
        i.add(a, check="test -f never-produced.txt")
    sync(i, a)
    before = i.git(a, "rev-parse", "HEAD").stdout.strip()
    r = i.run(
        [a],
        answers={
            "Write the report": {
                "artifact": False,
                "outcome": "finished",
                "output": "no deliverable",
            }
        },
    )
    assert bool(r["calls"]) == work
    commits = i.git(a, "log", "--format=%s", before + "..HEAD").stdout.splitlines()
    dirty = i.git(
        a, "status", "--porcelain", "--untracked-files=all"
    ).stdout.splitlines()
    records = len(commits) + bool(dirty)
    assert records <= (1 if work else 0), {
        "commits": commits,
        "pending": dirty,
        "run": r["run"],
    }


def test_one_runner_execution_writes_one_summary_record(tmp_path):
    i, a, b = pair(tmp_path)
    i.add(a)
    r = i.run([a])
    assert len(r["calls"]) == 1
    summaries = [e for e in i.records(a) if e["type"] == "run"]
    assert len(summaries) == 1 and summaries[0]["data"]["run"] == r["run"]["run"]
    sync(i, a)
    sync(i, b)
    assert len([e for e in i.records(b) if e["type"] == "run"]) == 1
