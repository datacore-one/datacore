"""Current jobcheck-to-taskrun repair chain, with external work kept local."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_repair import JobInstall, RepairInstall
import pytest
import json


@pytest.mark.parametrize("owner_approved", [False, True])
def test_repeated_failing_job_automatically_reaches_repair_work(
    tmp_path, owner_approved
):
    i = JobInstall(tmp_path)
    first = i.verify()
    second = i.verify()
    assert first.returncode == second.returncode == 1
    task = i.repair()
    assert task["assignee"] == "miles", task
    if owner_approved:
        i.ledger(i.space, "set", task["id"], "approved_by=owner")
    program = """import json,subprocess,sys
from pathlib import Path
prompt=sys.stdin.read()
assert 'Repair fixture-job' in prompt and 'pull request' in prompt
Path.home().joinpath('called').write_text('repair agent started')
subprocess.run(['gh','pr','create','--title','Fixture repair'],check=True,capture_output=True)
output=Path.cwd()/'1-system/0-inbox/repair-report.md'
output.parent.mkdir(parents=True,exist_ok=True)
output.write_text('Prepared repair: https://example.invalid/pr/1')
print(json.dumps({'result':str(output),'total_cost_usd':0}))
"""
    i.run_cli(i.space, "", runtime_program=program)
    assert (i.home / "called").exists(), (
        "repair is held for owner approval before automatic repair can run"
    )
    # A mere statement that a PR was made cannot satisfy this promise.
    prs = i.process(["gh", "pr", "list", "--json", "number"])
    assert prs.stdout.strip() != "[]", (
        "no repair pull request exists at the external PR boundary"
    )


@pytest.mark.parametrize('machine,expected',[('box','miles'),('worker','winston'),('personal','owner')])
def test_job_repair_routes_by_current_roster_and_is_filed_once(tmp_path,machine,expected):
    i=JobInstall(tmp_path)
    (i.root/'.datacore/registry/principals.yaml').write_text('principals:\n  owner: {kind: human, decision: final, hosts: [personal]}\n  miles: {kind: agent, role: chief of operations, hosts: [worker]}\n  winston: {kind: agent, role: chief of staff, hosts: [box]}\n')
    document=json.loads(i.manifest.read_text()); document['jobs'][0]['machine']=machine
    i.manifest.write_text(json.dumps(document))
    from _promise_live import LIB
    for _ in range(3):
        result=i.process([sys.executable,LIB/'jobcheck.py','run','--machine',machine,'--space',i.space,'--manifest',i.manifest],check=False)
        assert result.returncode==1
    task=i.repair()
    assert task['assignee']==expected and task['machine']==machine
    assert ('AI' not in task.get('tags',[]))==(expected=='owner')


def test_unavailable_repairer_escalates_to_owner_without_fake_assignment(tmp_path):
    i=RepairInstall(tmp_path)
    (i.root/'.datacore/registry/principals.yaml').write_text('principals:\n  owner: {kind: human, decision: final}\n  jobcheck: {kind: agent}\n')
    i.command('sweep'); i.command('recheck')
    assert i.alerts(), 'missing repairer was silent'
    assert not [t for t in i.state(i.space)[0].values() if t.get('assignee')=='miles']


def test_three_actual_failed_repair_checks_page_owner_once(tmp_path):
    i=RepairInstall(tmp_path); i.command('sweep')
    fault=next(f for f in i.sweep_state()['findings'] if not f['cleared_by_sweep'])
    tid=fault['item']
    i.ledger(i.space,'set',tid,'state=NEXT','approved_by=owner','check=grep -q HEALTHY result.txt')
    for n in range(3):
        run=i.run([i.space])
        assert [c['id'] for c in run['calls']]==[tid]
        assert i.state(i.space)[0][tid]['failures']==n+1
        if n<2:
            i.command('recheck'); assert not i.alerts()
    i.command('recheck'); sent=i.alerts()
    assert sent and fault['title'] in sent
    i.command('recheck'); assert i.alerts()==sent
    assert not i.run([i.space])['calls']
