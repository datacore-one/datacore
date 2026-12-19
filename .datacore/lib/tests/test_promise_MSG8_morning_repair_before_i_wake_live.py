"""Actual scheduled sweep/recheck writes the briefing consumed in the morning."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_repair import RepairInstall
import json
import shlex
import pytest
from datetime import datetime,timezone


def test_safe_rerun_then_delegate_and_only_owner_work_in_briefing(tmp_path):
    i = RepairInstall(tmp_path)
    i.command("sweep")
    assert (i.home / "service-reran").exists()
    remaining = [f for f in i.sweep_state()["findings"] if not f["cleared_by_sweep"]]
    assert len(remaining) == 1, remaining
    task = i.state(i.space)[0][remaining[0]["item"]]
    assert task["assignee"] == "miles"
    i.command("recheck")
    assert not i.alerts()
    assert not i.briefing()["still_failing"], (
        "the owner's briefing includes work that is still assigned to the repair agent"
    )


def test_briefing_separates_repaired_delegated_exhausted_and_human_faults(tmp_path):
    i=RepairInstall(tmp_path)
    i.fault.write_text('FAIL fixture-code  code producer failed\nFAIL fixture-exhausted  exhausted producer failed\n')
    delivery=i.home/'.datacore/state/undelivered-alerts.jsonl'
    delivery.parent.mkdir(parents=True,exist_ok=True)
    delivery.write_text(json.dumps({'at':datetime.now(timezone.utc).isoformat(),'sender':'fixture-owner-delivery','reason':'chat not found','host':'fixture','text_head':'owner delivery failed'})+'\n')
    i.command('sweep')
    tasks=i.state(i.space)[0]
    assert len(tasks)==2, tasks
    before=set(tasks)
    for t in tasks.values():
        body=t.get('body','').lower()
        assert 'pull request' in body and ('never merge' in body or 'do not merge' in body)
    exhausted=next(t for t in tasks.values() if 'fixture-exhausted' in t['title'])
    i.ledger(i.space,'set',exhausted['id'],'state=NEXT','approved_by=owner','check=grep -q HEALTHY result.txt')
    for _ in range(3): i.run([i.space],limit=1)
    i.command('recheck')
    report=i.briefing()
    failing='\n'.join(row['title'] for row in report['still_failing'])
    assert 'fixture-exhausted' in failing and 'fixture-owner-delivery' in failing
    assert 'fixture-code' not in failing, 'delegated fault was presented as owner work'
    assert any('fixture.service' in row['title'] for row in report['repaired'])
    assert 'review' not in json.dumps(report).lower() or 'pull request' not in json.dumps(report).lower(), 'nonexistent repair PR offered for review'
    i.command('sweep'); assert set(i.state(i.space)[0])==before


@pytest.mark.production
def test_current_repair_host_has_fresh_sweep_and_fragment_before_briefing():
    import fleet_reach as F
    import yaml
    from _promise_live import LIB
    jobs=yaml.safe_load((LIB/'jobs/manifest.yaml').read_text())['jobs']
    machines={j['machine'] for j in jobs if j['name'] in {'morning-repair-sweep','morning-repair-recheck'}}
    assert len(machines)==1, 'repair host scheduling contract unavailable'
    place=F.place(next(iter(machines)))
    scheduled=F.run_at(place,F.schedule_listing(place),timeout=45)
    assert scheduled.returncode==0, 'repair schedule not verified'
    assert any('0 2 * * *' in line and 'sweep' in line for line in scheduled.stdout.splitlines()), '02:00 sweep not scheduled'
    assert any('30 3 * * *' in line and 'recheck' in line for line in scheduled.stdout.splitlines()), '03:30 recheck not scheduled'
    code="import json; from pathlib import Path; h=Path.home(); p=max((h/'.datacore/cos/fragments').glob('*/repairs.json')); f=json.loads(p.read_text()); s=json.loads((h/'.datacore/state/morning-repair'/str(f['date']+'.json')).read_text()); print(json.dumps({'fragment':f,'fragment_mtime':p.stat().st_mtime,'swept_at':s['swept_at']}))"
    result=F.run_at(place,'python3 -c '+shlex.quote(code),timeout=45)
    assert result.returncode==0, 'repair artifacts not verified'
    evidence=json.loads(result.stdout)
    fragment=evidence['fragment']
    if fragment.get('switched')=='jobcheck':
        checked=datetime.fromtimestamp(evidence['fragment_mtime'],timezone.utc)
    else:
        checked=datetime.fromisoformat(fragment['checked_at'])
    swept=datetime.fromtimestamp(evidence['swept_at'],timezone.utc)
    assert 0<=(datetime.now(timezone.utc)-checked).total_seconds()<30*3600
    assert swept.date()==checked.date() and 2<=swept.hour<4 and swept<checked and checked.hour<4
