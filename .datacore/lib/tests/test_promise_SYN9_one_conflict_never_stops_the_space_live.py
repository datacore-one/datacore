"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync, commit
import pytest


@pytest.mark.parametrize('route', ['space-sync', 'dispatcher'])
def test_conflict_becomes_one_task_and_unrelated_work_keeps_flowing(tmp_path, route):
    i, a, b = pair(tmp_path)
    commit(i, a, "conflict.md", "base\n")
    sync(i, a)
    sync(i, b)
    commit(i, a, "conflict.md", "one\n")
    commit(i, a, 'incoming.md', 'incoming note')
    sync(i, a)
    commit(i, b, "conflict.md", "two\n")
    (b / "free.md").write_text("unrelated")
    tid = i.add(b, 'Outgoing task')
    if route == 'space-sync':
        r = sync(i, b)
        assert r['state'] != 'blocked', r
    else:
        i.env['DATACORE_ALERT_COMMAND'] = 'true'
        result = i.py("import sys; from pathlib import Path; import gitsync; "
                      "raise SystemExit(gitsync.run(Path(sys.argv[1]),also=[Path(sys.argv[2])]))", i.root, b, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
    sync(i, a)
    assert (a / "free.md").read_text() == "unrelated"
    assert (b / 'incoming.md').read_text() == 'incoming note'
    assert tid in i.state(a)[0]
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
    assert not (b / '.git/MERGE_HEAD').exists(), 'repository remains half merged'
    assert not i.git(b, 'diff', '--name-only', '--diff-filter=U').stdout.strip()
    assert '<<<<<<<' not in (b / 'conflict.md').read_text()
    (a / 'later-incoming.md').write_text('later incoming')
    sync(i, a)
    (b / 'later-outgoing.md').write_text('later outgoing')
    sync(i, b)
    sync(i, a)
    assert (a / 'later-outgoing.md').read_text() == 'later outgoing'
    assert (b / 'later-incoming.md').read_text() == 'later incoming'
    open_repairs = [t for t in i.state(b)[0].values() if 'conflict.md' in json.dumps(t) and t['state'] not in {'DONE','CANCELLED','DEFERRED'}]
    assert len(open_repairs) == 1, 'unresolved conflict disappeared from open work'
    assert 'conflict.md' in i.ledger(b, 'print').stdout, 'unresolved conflict absent from owner task list'
