"""Real delegation filing, task execution and owner notification."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_delegation import DelegationInstall
from _promise_live import ROOT
import json
import pytest


def test_owner_request_filed_by_winston_reaches_agent_and_saved_result(tmp_path):
    i = DelegationInstall(tmp_path)
    tid = i.file()
    r = i.run([i.space])
    assert [c["id"] for c in r["calls"]] == [tid]
    assert (i.space / "result.txt").read_text().strip()
    assert i.state(i.space)[0][tid]["state"] == "REVIEW", r
    assert any(
        e["type"] == "run" and e["data"]["tasks"][0]["task"] == tid
        for e in i.records(i.space)
    )


@pytest.mark.parametrize('instruction',['Prepare the requested document','Do this now: prepare the requested document'])
def test_actual_delegation_prompt_causes_work_and_records_its_verified_result(tmp_path,instruction):
    i=DelegationInstall(tmp_path)
    tid=i.file(instruction)
    (i.space/'0-inbox').mkdir()
    i.py("from pathlib import Path; import sys,taskledger as L; L.Ledger(Path(sys.argv[1]),'owner@fixture').set(sys.argv[2],check='test -s 0-inbox/report.md',properties={'SURFACE':'1-team/0-inbox/','DONE_WHEN':'saved complete report'})",i.space,tid)
    program=r"""import sys,json,re
from pathlib import Path
prompt=sys.stdin.read()
Path.home().joinpath('received-prompt.txt').write_text(prompt)
framing=prompt.splitlines()[0]
acting=(bool(re.search(r'\b(do|execute|complete|perform)\b',framing,re.I)) and not re.search(r'investigate|find and summarise|assess|plan only',prompt,re.I)
    and 'prepare the requested document' in prompt.lower() and '1-team/0-inbox/' in prompt and 'Task id:' in prompt)
if acting:
    Path('1-team/0-inbox/report.md').write_text('Saved complete requested document')
print(json.dumps({'is_error':False,'result':'1-team/0-inbox/report.md' if acting else 'Here is what I found; nothing written','total_cost_usd':0}))
"""
    i.run_cli(i.space,'',runtime_program=program)
    prompt=(i.home/'received-prompt.txt').read_text()
    assert instruction in prompt and tid in prompt and '1-team/0-inbox/' in prompt
    assert (i.space/'0-inbox/report.md').read_text()=='Saved complete requested document'
    task=i.state(i.space)[0][tid]
    assert task['state']=='REVIEW' and task['worker']=='miles@fixture'
    runs=[r for r in i.records(i.space) if r['type']=='run' and any(t['task']==tid for t in r['data']['tasks'])]
    assert runs and runs[-1]['writer']=='miles@fixture'
    evidence=json.dumps(runs[-1])
    assert '0-inbox/report.md' in evidence and task['check'] in evidence, 'durable completion lacks its check and result linkage'
    published=i.git(i.space,'show','HEAD:0-inbox/report.md',check=False)
    assert published.returncode==0 and published.stdout=='Saved complete requested document', 'verified result is absent from committed space history'


@pytest.mark.production
def test_published_weekly_delegations_finish_within_a_day_of_eligibility(tmp_path):
    import subprocess,time,os
    from datetime import datetime,timezone
    import spaces,roster,taskledger as L,actor_identity,taskrun
    is_human=lambda a: (actor_identity.principal_of(L.actor(a))[1] or {}).get('kind')=='human'
    chief=roster.by_role('chief of staff')
    assert chief, 'chief-of-staff identity unavailable: published outcomes not verified'
    now=time.time(); problems=[]
    for role in ('firm','system'):
        name=spaces.space_for(role,root=ROOT)
        assert name, f'{role} role unavailable: published outcomes not verified'
        remote=subprocess.run(['git','-C',str(ROOT/name),'remote','get-url','origin'],capture_output=True,text=True,timeout=30)
        assert remote.returncode==0 and remote.stdout.strip(), f'{role} origin unavailable'
        copy=tmp_path/role
        env=dict(os.environ)
        for key in ('GIT_CONFIG_GLOBAL','GIT_CONFIG_SYSTEM','GIT_CONFIG_NOSYSTEM'): env.pop(key,None)
        cloned=subprocess.run(['git','-c','core.hooksPath=/dev/null','clone','-q','--depth','1',remote.stdout.strip(),str(copy)],capture_output=True,text=True,timeout=180,env=env)
        assert cloned.returncode==0, f'{role} published history not verified (clone exit {cloned.returncode})'
        tasks,errors=L.state_of(copy)
        assert not errors and not L.check(copy), f'{role} published history has unreadable records'
        events,_=L.load(copy)
        cancelled_by={}
        for ev in sorted(events,key=L.order):
            if ev.get('type') in {'create','set'} and 'state' in (ev.get('data') or {}):
                if ev['data']['state']=='CANCELLED': cancelled_by[ev['task']]=ev.get('writer')
                else: cancelled_by.pop(ev['task'],None)
        for tid,t in tasks.items():
            if L.actor(t.get('created_by'))!=chief or not t.get('assignee') or t['assignee']==chief: continue
            if t.get('state')=='CANCELLED':
                canceller=cancelled_by.get(tid)
                if canceller and is_human(canceller): continue
            if t.get('state')=='WAITING' and str(t.get('waiting_for') or '').startswith('approval') and not taskrun.approved(events,tid,is_human,agent=L.actor(t['assignee'])): continue
            if is_human(t['assignee']): continue
            created=datetime.fromisoformat(t['created']).timestamp()
            if now-created>7*86400: continue
            scheduled_at=datetime.fromisoformat(t['scheduled']) if t.get('scheduled') else None
            if scheduled_at and scheduled_at.tzinfo is None: scheduled_at=scheduled_at.replace(tzinfo=timezone.utc)
            scheduled=scheduled_at.timestamp() if scheduled_at else created
            if now-max(created,scheduled)<=86400: continue
            runs=[entry for entry in L.log_entries(copy) if entry['type']=='run' and L.actor(entry['writer'])==t['assignee']]
            result=[entry for entry in runs if any(x.get('task')==tid and x.get('outcome')=='review' and x.get('check') and (x.get('result') or x.get('output') or x.get('files')) for x in entry['data'].get('tasks',[]))]
            if t['state'] not in {'REVIEW','DONE'} or L.actor(t.get('worker'))!=t['assignee'] or not t.get('check') or not result:
                problems.append((role,tid,t['assignee'],t['state']))
    assert not problems, problems
