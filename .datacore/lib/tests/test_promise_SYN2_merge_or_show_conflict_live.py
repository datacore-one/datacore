"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_sync import pair, sync, commit


@pytest.mark.parametrize("conflict", [False, True])
def test_concurrent_edits_survive_or_have_a_visible_conflict(tmp_path, conflict):
    i, a, b = pair(tmp_path)
    commit(i, a, "shared.md", "base\n")
    sync(i, a)
    sync(i, b)
    commit(i, a, "shared.md", "alpha\n")
    commit(i, b, "shared.md" if conflict else "other.md", "beta\n")
    sync(i, a)
    result = sync(i, b)
    sync(i, a)
    if conflict:
        report = json.dumps(result) + json.dumps(i.state(b)[0])
        assert "conflict" in report.lower(), report
        # Both authored commits remain reachable, even when one version is selected.
        all_text = i.git(b, "log", "--all", "--full-history", "-p", "--", "shared.md").stdout
        assert "alpha" in all_text and "beta" in all_text
    else:
        assert (a / "shared.md").read_text() == "alpha\n"
        assert (a / "other.md").read_text() == "beta\n"


@pytest.mark.parametrize("kind", ["separate-lines", "org-additions", "duplicate-org-id"])
def test_same_file_concurrent_edits_preserve_both_authored_changes(tmp_path, kind):
    i, a, b = pair(tmp_path)
    path = "notes.md" if kind == "separate-lines" else "notes.org"
    base = "first\nmiddle\nlast\n" if kind == "separate-lines" else "#+TITLE: Notes\n"
    commit(i, a, path, base)
    sync(i, a); sync(i, b)
    if kind == "separate-lines":
        left, right = base.replace("first", "Alpha"), base.replace("last", "Beta")
    else:
        left = base + "* Alpha\n:PROPERTIES:\n:ID: alpha\n:END:\n"
        right_id = "alpha" if kind == "duplicate-org-id" else "beta"
        right = base + f"* Beta\n:PROPERTIES:\n:ID: {right_id}\n:END:\n"
    commit(i, a, path, left); commit(i, b, path, right)
    sync(i, a); sync(i, b); sync(i, a)
    text = (b / path).read_text()
    assert not (b / '.git/MERGE_HEAD').exists()
    assert '<<<<<<<' not in text and '>>>>>>>' not in text
    if kind != "duplicate-org-id":
        assert "Alpha" in text and "Beta" in text, "independent authored edits were lost"
        assert (a / path).read_text() == text
        assert text.count('Alpha') == text.count('Beta') == 1
    else:
        tasks = [t for t in i.state(b)[0].values() if path in json.dumps(t)]
        assert tasks and "conflict" in str(tasks).lower(), "duplicate Org identity was silently selected"
        refs = i.git(b, "log", "--all", "--full-history", "--format=%H", "--", path).stdout.splitlines()
        versions = [i.git(b, "show", f"{ref}:{path}").stdout for ref in refs]
        assert left in versions and right in versions


def test_same_task_identity_from_two_writers_folds_once_and_preserves_both_records(tmp_path):
    i,a,b=pair(tmp_path)
    for space,writer,title in ((a,'left@fixture','Alpha'),(b,'right@fixture','Beta')):
        i.py("import sys; from pathlib import Path; import taskledger as L; "
             "L.Ledger(Path(sys.argv[1]),sys.argv[2]).append('create','same-task-id',{'title':sys.argv[3],'state':'NEXT'})",
             space,writer,title)
    sync(i,a); sync(i,b); sync(i,a)
    for space in (a,b):
        tasks,problems=i.state(space)
        assert set(tasks)=={'same-task-id'}, (tasks,problems)
        rows=[json.loads(line) for p in (space/'ledger').glob('*.jsonl') for line in p.read_text().splitlines()]
        assert {r['writer'] for r in rows}=={'left@fixture','right@fixture'} and len(rows)==2
    assert i.state(a)==i.state(b)
