"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync, commit


def test_conflict_becomes_one_task_and_unrelated_work_keeps_flowing(tmp_path):
    i, a, b = pair(tmp_path)
    commit(i, a, "conflict.md", "base\n")
    sync(i, a)
    sync(i, b)
    commit(i, a, "conflict.md", "one\n")
    sync(i, a)
    commit(i, b, "conflict.md", "two\n")
    (b / "free.md").write_text("unrelated")
    r = sync(i, b)
    sync(i, a)
    assert r["state"] != "blocked", r
    assert (a / "free.md").read_text() == "unrelated"
    tasks = [t for t in i.state(b)[0].values() if "conflict.md" in json.dumps(t)]
    assert len(tasks) == 1 and "conflict" in str(tasks).lower()
    files = [p.name for p in b.rglob("*") if ".git" not in p.relative_to(b).parts]
    assert not any(
        n.endswith((".bak", ".orig", ".rej")) or "conflicted copy" in n for n in files
    )
    sync(i, b)
    assert (
        len([t for t in i.state(b)[0].values() if "conflict.md" in json.dumps(t)]) == 1
    )
    revisions = i.git(b, "log", "--all", "--full-history", "--format=%H", "--", "conflict.md").stdout.splitlines()
    versions = [i.git(b, "show", f"{rev}:conflict.md").stdout for rev in revisions]
    assert "one\n" in versions and "two\n" in versions, "a conflicting version cannot be recovered"
