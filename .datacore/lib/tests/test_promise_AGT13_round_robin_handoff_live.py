"""Real delegation filing, task execution and owner notification."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
import json
from _promise_delegation import DelegationInstall
from _promise_live import ROOT


def checked_round(task,run,receiver,since=0):
    from datetime import datetime
    if task.get('state') not in {'REVIEW','DONE'} or (task.get('worker') or '').split('@')[0]!=receiver: return False
    if run.get('type')!='run' or run.get('writer','').split('@')[0]!=receiver: return False
    try:
        if datetime.fromisoformat(run['at']).timestamp()<since: return False
    except (ValueError,KeyError,TypeError): return False
    return any(x.get('task')==task['id'] and x.get('outcome')=='review' and task.get('check') and x.get('check')==task['check'] and (x.get('artifact_commit') or x.get('commit')) for x in run['data'].get('tasks',[]))


def test_round_grader_rejects_wrong_worker_stale_and_unverified_results():
    import copy
    from datetime import datetime
    task={'id':'round','worker':'receiver@host','state':'REVIEW','check':'test -s result.txt'}
    run={'writer':'receiver@host','type':'run','at':'2026-01-02T00:00:00+00:00','data':{'tasks':[{'task':'round','outcome':'review','check':task['check'],'artifact_commit':'a'*40}]}}
    since=datetime.fromisoformat('2026-01-01T00:00:00+00:00').timestamp()
    assert checked_round(task,run,'receiver',since)
    for kind in ('wrong-worker','stale','no-commit','no-check','other-task','no-loop'):
        bad=copy.deepcopy(run)
        if kind=='wrong-worker': bad['writer']='other@host'
        elif kind=='stale': bad['at']='2025-12-01T00:00:00+00:00'
        elif kind=='no-commit': bad['data']['tasks'][0].pop('artifact_commit')
        elif kind=='no-check': bad['data']['tasks'][0].pop('check')
        elif kind=='other-task': bad['data']['tasks'][0]['task']='other'
        else: bad['data']['tasks']=[]
        assert not checked_round(task,bad,'receiver',since),kind


@pytest.mark.parametrize(
    "sender,receiver",
    [
        (sender, receiver)
        for sender in ("winston", "miles", "tris", "data")
        for receiver in ("winston", "miles", "tris", "data")
        if sender != receiver
    ],
)
def test_each_allowed_handoff_runs_after_required_independent_approval(
    tmp_path, sender, receiver
):
    i = DelegationInstall(tmp_path)
    s = i.space
    tid = i.file("Delegated report", sender=sender, assignee=receiver)
    # The independent review gate is preserved: chief-of-staff reviews other
    # agents' work; the owner reviews work authored by or assigned to the chief.
    if sender == "winston" or receiver == "winston":
        i.ledger(s, "set", tid, "assignee=" + receiver, writer="owner@fixture")
    else:
        i.ledger(s, "set", tid, "approved_by=winston", writer="winston@fixture")
    r = i.run([s], writer=receiver + "@fixture")
    assert [c["id"] for c in r["calls"]] == [tid] and not r["calls"][0]["plan_only"], r
    assert i.state(s)[0][tid]["state"] == "REVIEW"
    assert (s / "result.txt").is_file()
    assert any(checked_round(i.state(s)[0][tid],entry,receiver) for entry in i.records(s)), 'completion lacks its actual check and artifact commit'


def test_disallowed_pair_is_refused_without_a_saved_task(tmp_path):
    i=DelegationInstall(tmp_path)
    cfg=i.root/'.datacore/config'; cfg.mkdir()
    (cfg/'approvals_policy.yaml').write_text('version: 1\napprover: owner\ncosign_effects: []\nprincipals:\n  tris: {may_delegate_to: []}\n  miles: {may_delegate_to: []}\n')
    i.py('from pathlib import Path; import sys,approvals_policy as P; assert P.load_policy(Path(sys.argv[1])).principals["tris"]["may_delegate_to"] == []',cfg/'approvals_policy.yaml')
    result=i.py("import sys,json,delegation as D; print(json.dumps(D.file(sys.argv[1],{'title':'Forbidden handoff','assignee':'miles'},sender='tris',host='fixture',agent_writer='tris@fixture',is_person=D._roster_is_person,**D.filing_defaults())))",i.space)
    tid,reason=json.loads(result.stdout)
    assert not tid and reason, 'forbidden delegation was filed'
    assert not i.state(i.space)[0], 'refused handoff left a task'


def test_omitting_receiving_worker_never_counts_as_a_completed_round(tmp_path):
    i=DelegationInstall(tmp_path)
    tid=i.file('Unexecuted delegation')
    for other in ('winston','tris','data'):
        assert not i.run([i.space],writer=other+'@fixture')['calls']
    t=i.state(i.space)[0][tid]
    assert t['state'] not in {'DONE','REVIEW'} and not t.get('worker')
    assert not [r for r in i.records(i.space) if r['type']=='run' and any(t.get('task')==tid for t in r['data'].get('tasks',[]))]


@pytest.mark.production
def test_installed_allowed_pairs_have_recent_completed_rounds():
    import time
    from datetime import datetime
    import approvals_policy,taskledger as L,actor_identity,roster
    policy=approvals_policy.load_policy()
    assert policy.principals, 'installed delegation policy unavailable: pair coverage not verified'
    agents={name for name,entry in roster.entries().items() if entry.get('kind')=='agent'}
    principal=lambda name: actor_identity.principal_of(L.actor(name))[0] or L.actor(name)
    pairs={(principal(sender),principal(receiver)) for sender,limits in policy.principals.items() for receiver in limits.get('may_delegate_to',[]) if principal(sender) in agents and principal(receiver) in agents and principal(sender)!=principal(receiver)}
    assert pairs, 'installed policy enumerates no allowed handoffs'
    completed=set(); errors=[]
    for space in ROOT.iterdir():
        if not space.is_dir() or not space.name[0:1].isdigit(): continue
        tasks,problems=L.state_of(space); errors.extend(problems); errors.extend(L.check(space))
        runs=list(L.log_entries(space))
        for tid,t in tasks.items():
            if t.get('drill')!='delegation-fleet-exercise' and not tid.startswith('delegation-fleet-exercise-'): continue
            pair=(principal(t.get('created_by')),principal(t.get('assignee')))
            if pair not in pairs or t.get('state') not in {'REVIEW','DONE'}: continue
            task={**t,'worker':principal(t.get('worker'))}
            if any(checked_round(task,{**r,'writer':principal(r['writer'])},pair[1],time.time()-8*86400) for r in runs): completed.add(pair)
    assert not errors, 'installed handoff history unreadable'
    assert pairs<=completed, f'allowed handoffs lack fresh verified rounds: {sorted(pairs-completed)}'
