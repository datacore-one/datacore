"""The real sync path uses its FSM and never skips same-tree incoming history."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_arch import observe
from _promise_sync import pair, sync, commit
from _promise_live import LIB
import json


def test_live_git_publication_changes_when_only_the_planner_decision_changes(tmp_path):
    # A disposable implementation mutation proves the plan controls effects.
    # Calling the planner and ignoring it cannot pass this judge.
    i,a,b=pair(tmp_path)
    i.git(a,'commit','--allow-empty','-qm','normal planned publication')
    normal=i.git(a,'rev-parse','HEAD').stdout.strip(); sync(i,a)
    assert i.git(a,'rev-parse','origin/main').stdout.strip()==normal
    i.git(a,'commit','--allow-empty','-qm','publication must obey a held plan')
    pending=i.git(a,'rev-parse','HEAD').stdout.strip()
    copy=i.home/'mutant-lib'; copy.mkdir()
    wrapper="\n_real_plan_sync=plan_sync\ndef plan_sync(*args,**kwargs):\n    from dataclasses import replace\n    from algos.sync_fsm import SyncAction\n    return replace(_real_plan_sync(*args,**kwargs),action=SyncAction.HOLD_FOR_HUMAN,reason='mutation: hold publication')\n"
    (copy/'gitsync.py').write_text((LIB/'gitsync.py').read_text()+wrapper)
    i.env['PYTHONPATH']=str(copy)+':'+str(LIB)
    sync(i,a)
    remote=i.git(a,'ls-remote','origin','refs/heads/main').stdout.split()[0]
    assert remote==normal and remote!=pending, 'live sync ignored its planner hold and published anyway'


def test_repeated_live_sync_remembers_tree_and_reports_actual_merkle_decision(tmp_path):
    i,a,b=pair(tmp_path)
    source="""import sys,json
from pathlib import Path
import gitsync
plans=[]
def trace(frame,event,arg):
    if frame.f_code.co_name=='plan_sync' and frame.f_code.co_filename.endswith('/gitsync.py') and event=='return':
        plans.append({'previous':frame.f_locals.get('last_synced_tree_oid'),'action':str(arg.action),'reason':arg.reason})
sys.setprofile(trace)
result=gitsync.sync_repo(Path(sys.argv[1]),'knowledge')
sys.setprofile(None)
print('PLANS='+json.dumps(plans))
"""
    i.py(source,a)
    observed=i.py(source,a)
    plans=json.loads(next(line.removeprefix('PLANS=') for line in observed.stdout.splitlines() if line.startswith('PLANS=')))
    tree=i.git(a,'rev-parse','HEAD^{tree}').stdout.strip()
    assert any(p['previous']==tree and 'merkle' in p['reason'].lower() and 'NOOP' in p['action'] for p in plans), plans
    # Remembering a tree must not suppress a new commit with identical content.
    i.git(b,'commit','--allow-empty','-qm','incoming empty commit')
    incoming=i.git(b,'rev-parse','HEAD').stdout.strip()
    i.git(b,'push')
    i.py(source,a)
    assert i.git(a,'merge-base','--is-ancestor',incoming,'HEAD',check=False).returncode==0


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
