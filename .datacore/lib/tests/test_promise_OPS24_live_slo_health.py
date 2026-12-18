"""Actual health output must consume SLO windows and never green unknown evidence."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_arch import observe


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
    assert ["algos/slo.py", "evaluate_burn_rate"] in result["calls"], (
        "live health bypasses multi-window error budgets"
    )
    if observations:
        assert ["algos/slo.py", "update"] in result["calls"], (
            "live health bypasses EWMA anomalies"
        )
