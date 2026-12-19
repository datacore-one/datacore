"""Real delegation filing, task execution and owner notification."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_delegation import DelegationInstall


@pytest.mark.parametrize("outcome", ["finished", "unknown"])
def test_owner_gets_result_or_explanation_without_asking(tmp_path, outcome):
    i = DelegationInstall(tmp_path)
    tid = i.file()
    r = i.run(
        [i.space],
        answers={
            "Prepare the requested document": {
                "outcome": outcome,
                "output": "saved result"
                if outcome == "finished"
                else "dependency unavailable",
                "artifact": outcome == "finished",
            }
        },
    )
    assert r["calls"]
    i.notify()
    own = [m["text"] for m in i.deliveries() if m["to"] == "owner"]
    assert own and any("Prepare the requested document" in m for m in own), own
    if outcome == "finished":
        assert i.state(i.space)[0][tid]["state"] == "REVIEW"
        assert (i.space / "result.txt").is_file()
        assert "result.txt" in " ".join(own), "owner was not given the saved result location"
    else:
        assert "dependency unavailable" in " ".join(own), (
            "owner was not told the actual blocker"
        )
    before = len(i.deliveries())
    i.notify()
    assert len(i.deliveries()) == before, "same request stage was sent repeatedly"


@pytest.mark.parametrize("hours", [0.249, 0.251, 23.99, 24.01])
def test_request_stage_deadlines_use_real_persisted_tasks(tmp_path, hours):
    import json

    i = DelegationInstall(tmp_path)
    tid = i.file()
    result = i.py("""import json,sys
from pathlib import Path
import delegation as D
space=Path(sys.argv[1]); tid=sys.argv[2]; hours=float(sys.argv[3])
state=D.read_space(space,fetch=False); task=state.tasks[tid]
now=D.secs(task['created'])+hours*3600
sent=[]
def send(text,to): sent.append({'text':text,'to':to}); return True
args=dict(now=now,state_path=space/'request-state.json',send=send)
D.report_requests({space.name:state},**args)
first=len(sent); D.report_requests({space.name:state},**args)
print(json.dumps({'sent':sent,'first':first,'stages':D.request_stages(state,tid,task,now)}))
""", i.space, tid, hours)
    data = json.loads(result.stdout)
    assert len(data['sent']) == data['first'] == 1, data
    owner_text='\n'.join(m['text'] for m in data['sent'] if m['to']=='owner')
    stages = dict(data['stages'])
    assert ('late_pickup' in stages) == (hours > .25), data
    assert ('not picked up' in owner_text.lower()) == (hours > .25), owner_text
    assert ('late_check' in stages) == (hours > 24), data
    assert ('not checked' in owner_text.lower()) == (hours > 24), owner_text


@pytest.mark.parametrize('artifact', ['valid','missing','wrong'])
def test_independent_canary_confirmer_rechecks_actual_result_before_done(tmp_path,artifact):
    import json
    i=DelegationInstall(tmp_path)
    result=i.py("""from pathlib import Path
import json,sys,delegation as D,taskledger as L
s=Path(sys.argv[1]); verdict=s/'canary-verdict.json'
D.canary(s,writer='winston@fixture',assignee='miles',now=1800000000,verdict_path=verdict)
tid=json.loads(verdict.read_text())['item']; task=L.state_of(s)[0][tid]
L.Ledger(s,'miles@fixture').claim(tid)
L.Ledger(s,'miles@fixture').set(tid,state='REVIEW')
L.Ledger(s,'miles@fixture').release(tid)
print('TASK='+json.dumps({'id':tid,'check':task['check'],'body':task['body']}))
""",i.space)
    data=json.loads(next(l.removeprefix('TASK=') for l in result.stdout.splitlines() if l.startswith('TASK=')))
    # Use the actual canary producer's public expected output and check.
    task=i.state(i.space)[0][data['id']]
    if artifact!='missing':
        path=next(__import__('re').finditer(r'0-inbox/[^\s"\']+\.txt',data['check'])).group()
        target=i.space/path; target.parent.mkdir(exist_ok=True)
        n=len(data['body'].splitlines())
        target.write_text(str(n if artifact=='valid' else n+1)+'\n')
    i.py("from pathlib import Path; import sys,delegation as D; s=Path(sys.argv[1]); D.canary(s,writer='winston@fixture',assignee='miles',now=1800000300,verdict_path=s/'canary-verdict.json')",i.space)
    events=[json.loads(line) for p in (i.space/'ledger').glob('*.jsonl') for line in p.read_text().splitlines()]
    confirms=[e for e in events if e['task']==data['id'] and e['data'].get('state')=='DONE']
    if artifact=='valid':
        assert confirms and all(e['writer']=='winston@fixture' for e in confirms)
    else:
        assert not confirms, 'independent confirmer closed unverified or wrong output'
