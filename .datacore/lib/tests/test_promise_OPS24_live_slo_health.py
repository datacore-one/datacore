"""Actual health output must consume SLO windows and never green unknown evidence."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install, LIB
from _promise_arch import observe
import os
import json
import shutil

DEV_LIB = LIB.parent / "modules" / "dev" / "lib"


def _add_dev_lib(install):
    install.env["PYTHONPATH"] = os.pathsep.join([install.env["PYTHONPATH"], str(DEV_LIB)])


@pytest.mark.parametrize('detector',['burn','ewma'])
def test_live_health_output_depends_on_actual_detector_decisions(tmp_path,detector):
    i=Install(tmp_path); _add_dev_lib(i); s=i.repo()
    registry=i.root/'.datacore/registry'; registry.mkdir()
    (registry/'principals.yaml').write_text('principals:\n  worker: {kind: agent}\n')
    i.py("from pathlib import Path; import sys,taskledger as L; log=L.Log(Path(sys.argv[1]),'worker@fixture'); [log.write('metric.attest',{'metric':'job.verify','job':'probe','ok':True,'failures':[]}) for _ in range(30)]",s)
    query="from pathlib import Path; import sys,json,reliability_scoreboard as S; print(json.dumps(S.principal_rows(Path(sys.argv[1])),sort_keys=True))"
    normal=json.loads(i.py(query,i.root).stdout)
    assert normal and normal[0]['ok'] is True
    copy=i.home/'mutant-lib'; shutil.copytree(LIB,copy,ignore=shutil.ignore_patterns('tests','__pycache__','*.pyc'))
    target=copy/'algos/slo.py'
    wrapper=("\n_real_burn=evaluate_burn_rate\ndef evaluate_burn_rate(**kwargs):\n    from dataclasses import replace\n    return replace(_real_burn(**kwargs),severity=AlertSeverity.PAGE)\n" if detector=='burn' else
        "\n_real_update=EWMA.update\ndef _mutated_update(self,value):\n    from dataclasses import replace\n    return replace(_real_update(self,value),is_anomaly=True)\nEWMA.update=_mutated_update\n")
    target.write_text(target.read_text()+wrapper)
    i.env['PYTHONPATH']=os.pathsep.join([str(copy),str(DEV_LIB)])
    mutated=json.loads(i.py(query,i.root).stdout)
    assert len(mutated)==1 and mutated[0]['ok'] is False, f'live health ignores {detector} alarm: owner health stayed green'


def test_live_health_recovers_and_aged_observations_become_unknown(tmp_path):
    i=Install(tmp_path)
    _add_dev_lib(i)
    s=i.repo()
    registry=i.root/'.datacore/registry'
    registry.mkdir()
    (registry/'principals.yaml').write_text('principals:\n  worker: {kind: agent}\n')
    result=i.py("""from pathlib import Path
from datetime import datetime,timezone
import sys,json,taskledger as L,reliability_scoreboard as S
space=Path(sys.argv[1]); root=space.parent
def row(at): return S.principal_rows(root,now=datetime.fromisoformat(at).timestamp(),hours=1)[0]
L.Log(space,'worker@fixture',clock=lambda:'2026-01-01T00:00:00+00:00').write('metric.attest',{'metric':'job.verify','job':'probe','ok':False,'failures':['producer failed']})
failed=row('2026-01-01T00:01:00+00:00')
L.Log(space,'worker@fixture',clock=lambda:'2026-01-01T00:02:00+00:00').write('metric.attest',{'metric':'job.verify','job':'probe','ok':True,'failures':[]})
recovered=row('2026-01-01T00:03:00+00:00')
aged=row('2026-01-01T02:03:00+00:00')
print(json.dumps([failed,recovered,aged]))
""",s)
    failed,recovered,aged=json.loads(result.stdout)
    assert failed['ok'] is False and recovered['ok'] is True and aged['ok'] is None, (failed,recovered,aged)


@pytest.mark.parametrize(
    "short,long,expected",
    [(0, 0, "OK"), (7, 7, "TICKET"), (15, 15, "PAGE"), (15, 0, "OK"), (0, 15, "OK")],
)
def test_both_windows_must_cross_threshold_and_recover(tmp_path, short, long, expected):
    i = Install(tmp_path)
    r = i.py(
        """import sys
from algos.slo import evaluate_burn_rate,EWMA
short,long=int(sys.argv[1]),int(sys.argv[2])
r=evaluate_burn_rate(short_errors=short,short_total=100,long_errors=long,long_total=100)
assert r.severity.value==sys.argv[3],r
recovered=evaluate_burn_rate(short_errors=0,short_total=100,long_errors=0,long_total=100)
assert recovered.severity.value=='OK'
ewma=EWMA(alpha=.2,z_threshold=3,warmup=5)
assert not any(ewma.update(10).is_anomaly for _ in range(10))
assert ewma.update(100).is_anomaly
tail=[ewma.update(10) for _ in range(100)]
assert not tail[-1].is_anomaly and abs(tail[-1].mean-10)<.01
print('threshold and recovery verified')
""",
        short,
        long,
        expected,
    )
    assert r.stdout.strip() == "threshold and recovery verified"


@pytest.mark.parametrize("observations", [0, 20])
def test_health_uses_burn_rate_and_ewma_on_real_recorded_results(
    tmp_path, observations
):
    i = Install(tmp_path)
    _add_dev_lib(i)
    s = i.repo()
    registry = i.root / ".datacore/registry"
    registry.mkdir()
    (registry / "principals.yaml").write_text("principals:\n  worker: {kind: agent}\n")
    i.py(
        "from pathlib import Path; import sys,datetime; import taskledger as L; "
        "log=L.Log(Path(sys.argv[1]),'worker@fixture'); "
        "[log.write('metric.attest',{'metric':'job.verify','job':'probe','ok':False,'failures':['local service failed']}) "
        "for _ in range(int(sys.argv[2]))]",
        s,
        observations,
    )
    result = observe(
        i,
        "from pathlib import Path; import reliability_scoreboard as S; "
        "result=S.principal_rows(Path(sys.argv[1]))",
        i.root,
    )
    assert len(result["result"]) == 1
    row = result["result"][0]
    if not observations:
        assert row["ok"] is None, "missing evidence was green"
    else:
        assert row["ok"] is False, "recorded failure was green"
    if observations:
        assert ["algos/slo.py", "evaluate_burn_rate"] in result["calls"], (
            "live health bypasses multi-window error budgets"
        )
        assert ["algos/slo.py", "update"] in result["calls"], (
            "live health bypasses EWMA anomalies"
        )
