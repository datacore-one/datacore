"""A missed duty reaches its owner, and only exhausted repairs reach the person."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_repair import RepairInstall
import json
import time
from datetime import datetime,timedelta,timezone


@pytest.mark.parametrize("escalation", ["three-checks", "24-hours"])
def test_red_duty_is_repaired_before_owner_is_paged(tmp_path, escalation):
    i = RepairInstall(tmp_path)
    venture = i.repo("5-venture")
    (venture / "venture.yaml").write_text(
        "name: venture\nstage: growth\nnightshift: {enabled: true}\nroles:\n  cio:\n    agent: miles\n    cadences: {daily: [geo-research]}\n"
    )
    i.py(
        """import sys,os
os.environ['DATACORE_ACTOR']='miles'
from datetime import datetime,timedelta,timezone
import taskledger as L
L.Log(sys.argv[1],'miles@fixture',clock=lambda:(datetime.now(timezone.utc)-timedelta(days=3)).isoformat()).write(
 'metric.attest',{'metric':'cadence.registration','slugs':{'cadence-venture-cio-geo-research':'46 5 * * *'}})
""",
        venture,
    )
    i.command("sweep")
    findings = [f for f in i.sweep_state()["findings"] if f["kind"] == "cadence"]
    assert len(findings) == 1 and findings[0].get("item"), findings
    f = findings[0]
    task = i.state(i.space)[0][f["item"]]
    assert task["assignee"] == "miles"
    i.command("recheck")
    assert not i.alerts(), i.alerts()
    if escalation == "24-hours":
        old = i.sweep_state()
        old["swept_at"] = time.time() - 24.01 * 3600
        yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
        (i.home / ".datacore/state/morning-repair" / f"{yesterday}.json").write_text(json.dumps(old))
    else:
        i.ledger(
            i.space,
            "set",
            task["id"],
            "state=WAITING",
            "waiting_for=a person: the check failed three times",
            "failures=3",
        )
    i.command("recheck")
    assert "cadence venture cio" in i.alerts(), i.alerts()


@pytest.mark.parametrize('hours,expected',[(23.99,False),(24.01,True)])
def test_owner_escalation_uses_elapsed_hours_not_only_yesterdays_filename(tmp_path,hours,expected):
    i=RepairInstall(tmp_path); i.command('sweep')
    old=i.sweep_state(); old['swept_at']=time.time()-hours*3600
    yesterday=datetime.now(timezone.utc).date()-timedelta(days=1)
    (i.home/'.datacore/state/morning-repair'/f'{yesterday}.json').write_text(json.dumps(old))
    i.command('recheck')
    assert bool(i.alerts()) is expected, f'{hours} elapsed hours: {i.alerts()}'


@pytest.mark.parametrize('hours,expected',[(29.99,'green'),(30.01,'red')])
def test_scheduled_cadence_window_boundary_uses_actual_registration(tmp_path,hours,expected):
    i=RepairInstall(tmp_path); space=i.repo('5-venture')
    result=i.py("""import os
os.environ['DATACORE_ACTOR']='miles'
from pathlib import Path
from datetime import datetime,timedelta,timezone
import sys,json,taskledger as L,cadence_liveness as C
s=Path(sys.argv[1]); at=(datetime.now(timezone.utc)-timedelta(hours=float(sys.argv[2]))).isoformat()
L.Log(s,'miles@fixture',clock=lambda:at).write('metric.attest',{'metric':'cadence.registration','slugs':{'cadence-venture-cio-geo-research':'46 5 * * *'}})
print(json.dumps(C.scheduled_state(s,'venture','miles','cio','daily','geo-research',datetime.now(timezone.utc).date())))
""",space,hours)
    assert json.loads(result.stdout)[0]==expected,result.stdout


@pytest.mark.parametrize('days,expected',[(1,'ok'),(2,'overdue')])
def test_ledger_backed_cadence_window_has_its_declared_owner(tmp_path,days,expected):
    from _promise_live import LIB
    i=RepairInstall(tmp_path); space=i.repo('5-venture')
    tid=i.add(space,'Repeating duty',scheduled='2026-01-01',repeat='+1d',cadence_key='venture/cio/daily/fixture',cadence_frequency='daily')
    result=i.py("""from pathlib import Path
from datetime import date,timedelta
import sys,json
sys.path.insert(0,sys.argv[1])
import cadence_tasks
print(json.dumps(cadence_tasks.liveness(Path(sys.argv[2]),today=date(2026,1,1)+timedelta(days=int(sys.argv[3])))))
""",LIB.parent/'modules/ventures/lib',i.root,days)
    rows=json.loads(result.stdout)
    assert len(rows)==1 and rows[0]['id']==tid and rows[0]['status']==expected and rows[0]['assignee']=='miles',rows
