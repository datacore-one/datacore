"""The real sync path uses its FSM and never skips same-tree incoming history."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_arch import observe
from _promise_sync import pair, sync, commit


@pytest.mark.parametrize("change", ["same", "changed-tree", "ahead-empty", "behind-empty", "dirty"])
def test_last_synced_tree_short_circuit_never_hides_pending_history(tmp_path, change):
    i, a, b = pair(tmp_path)
    previous = i.git(a, "rev-parse", "HEAD^{tree}").stdout.strip()
    if change == "changed-tree":
        commit(i, a, "new.md", "new tree")
        sync(i, a); sync(i, b)
    elif change == "ahead-empty":
        i.git(a, "commit", "--allow-empty", "-qm", "pending local history")
    elif change == "behind-empty":
        i.git(b, "commit", "--allow-empty", "-qm", "pending remote history")
        i.git(b, "push"); i.git(a, "fetch")
    elif change == "dirty":
        (a / "uncommitted.md").write_text("pending content")
    result = observe(i, "from pathlib import Path; from dataclasses import asdict; import gitsync; "
                     "result=asdict(gitsync.plan_sync(Path(sys.argv[1]),'main',last_synced_tree_oid=sys.argv[2]))", a, previous)
    expected = {"same":"NOOP", "changed-tree":"NOOP", "ahead-empty":"PUSH", "behind-empty":"FAST_FORWARD", "dirty":"COMMIT_AND_SYNC"}
    assert result["result"]["action"] == expected[change], result
    assert ("merkle" in result["result"]["reason"].lower()) == (change == "same"), result


@pytest.mark.parametrize(
    "state", ["CLEAN", "AHEAD", "BEHIND", "DIVERGED", "DIRTY", "CONFLICT"]
)
def test_real_sync_uses_fsm_and_preserves_every_commit(tmp_path, state):
    i, a, b = pair(tmp_path)
    if state == "CONFLICT":
        commit(i, a, "same.md", "base\n")
        sync(i, a)
        sync(i, b)
        commit(i, a, "same.md", "ours\n")
        commit(i, b, "same.md", "theirs\n")
        i.git(b, "push")
        i.git(a, "fetch")
        assert i.git(a, "merge", "origin/main", check=False).returncode != 0
    else:
        if state in {"AHEAD", "DIVERGED"}:
            i.git(a, "commit", "--allow-empty", "-qm", "local history")
        if state in {"BEHIND", "DIVERGED"}:
            i.git(b, "commit", "--allow-empty", "-qm", "remote history")
            i.git(b, "push")
            i.git(a, "fetch")
        if state == "DIRTY":
            (a / "new.md").write_text("new content")
    heads = [i.git(p, "rev-parse", "HEAD").stdout.strip() for p in (a, b)]
    planned = observe(
        i,
        "from pathlib import Path; from dataclasses import asdict; import gitsync; "
        "result=asdict(gitsync.plan_sync(Path(sys.argv[1]),'main'))",
        a,
    )
    assert planned["result"]["state"] == state, planned
    r = observe(
        i,
        "from pathlib import Path; import gitsync; "
        "result=gitsync.sync_repo(Path(sys.argv[1]),'knowledge')",
        a,
    )
    if state == "CONFLICT":
        assert r["result"]["state"] == "blocked"
    else:
        sync(i, b)
        for head in heads:
            assert (
                i.git(
                    b, "merge-base", "--is-ancestor", head, "HEAD", check=False
                ).returncode
                == 0
            )
        if state == "DIRTY":
            assert (b / "new.md").read_text() == "new content"
    assert ["gitsync.py", "plan_sync"] in r["calls"], (
        "live sync bypasses the FSM/tree-OID decision"
    )
