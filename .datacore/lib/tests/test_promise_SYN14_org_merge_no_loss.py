"""Actual Org sync retains content and surfaces semantic conflicts."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_arch import observe
from _promise_sync import pair, sync, commit

BASE = "#+TITLE: Retained preamble\n* TODO Parent\n:PROPERTIES:\n:ID: stable\n:OWNER: human\n:END:\nBody\n"


def test_identity_merge_preserves_all_original_content(tmp_path):
    i = Install(tmp_path)
    r = observe(
        i,
        "from algos.org_tree_merge import merge_org_trees; "
        "text,conflicts=merge_org_trees(sys.argv[1],sys.argv[1],sys.argv[1]); "
        "result={'text':text,'conflicts':[str(c) for c in conflicts]}",
        BASE,
    )
    assert r["result"]["text"] == BASE and not r["result"]["conflicts"], r


def test_plain_identity_merge_keeps_heading_id_properties_and_body(tmp_path):
    i = Install(tmp_path)
    text = BASE.split('\n', 1)[1]
    result = observe(i, "from algos.org_tree_merge import merge_org_trees; "
                     "text,conflicts=merge_org_trees(sys.argv[1],sys.argv[1],sys.argv[1]); "
                     "result={'text':text,'conflicts':[str(c) for c in conflicts]}", text)
    assert result['result'] == {'text': text, 'conflicts': []}, result


@pytest.mark.parametrize(
    "case", ["stars-and-property-deletion", "add-add", "delete-modify"]
)
def test_semantic_org_changes_reach_real_sync_without_silent_loss(tmp_path, case):
    i, a, b = pair(tmp_path)
    commit(i, a, "notes.org", BASE)
    sync(i, a)
    sync(i, b)
    if case == "stars-and-property-deletion":
        ours = BASE.replace("* TODO", "** TODO")
        theirs = BASE.replace(":OWNER: human\n", "")
    elif case == "add-add":
        ours = BASE + "* Alpha\n:PROPERTIES:\n:ID: added\n:END:\n"
        theirs = BASE + "* Beta\n:PROPERTIES:\n:ID: added\n:END:\n"
    else:
        ours = "#+TITLE: Retained preamble\n"
        theirs = BASE.replace("Body", "Changed body")
    commit(i, a, "notes.org", ours)
    commit(i, b, "notes.org", theirs)
    ours_ref = i.git(a, "rev-parse", "HEAD").stdout.strip()
    theirs_ref = i.git(b, "rev-parse", "HEAD").stdout.strip()
    sync(i, a)
    r = observe(
        i,
        "from pathlib import Path; import gitsync; "
        "result=gitsync.sync_repo(Path(sys.argv[1]),'knowledge')",
        b,
    )
    assert "#+TITLE: Retained preamble" in (b / "notes.org").read_text()
    if case == "stars-and-property-deletion":
        text = (b / "notes.org").read_text()
        assert text == BASE.replace('* TODO', '** TODO').replace(':OWNER: human\n', ''), text
    else:
        conflicts = [t for t in i.state(b)[0].values() if "notes.org" in str(t)]
        assert conflicts, "conflict was not surfaced as a task"
        revisions = i.git(
            b, "log", "--all", "--full-history", "--format=%H", "--", "notes.org"
        ).stdout.splitlines()
        versions = [i.git(b, "show", f"{rev}:notes.org").stdout for rev in revisions]
        assert ours in versions and theirs in versions, (
            "one conflicting version is no longer recoverable"
        )
        description = "\n".join(str(t) for t in conflicts).lower()
        described_sides = (
            ("alpha" in description and "beta" in description)
            if case == "add-add"
            else ("delet" in description and "changed body" in description)
        )
        linked_sides = ours_ref in description and theirs_ref in description
        assert "conflict" in description and (described_sides or linked_sides), (
            "owner conflict task does not describe the competing edits",
            conflicts,
        )
    assert ["algos/org_tree_merge.py", "merge_org_trees"] in r["calls"], (
        "live Org sync bypasses semantic merger"
    )
