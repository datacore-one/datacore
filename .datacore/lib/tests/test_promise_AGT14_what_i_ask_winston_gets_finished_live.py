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


@pytest.mark.parametrize("hours", [0.25, 23.99, 24.01])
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
    assert "Miles has it" in data['sent'][0]['text'], data
    stages = dict(data['stages'])
    assert ('late_check' in stages) == (hours > 24), data
