"""A missed duty reaches its owner, and only exhausted repairs reach the person."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_repair import RepairInstall


@pytest.mark.parametrize("escalation", ["three-checks", "24-hours"])
def test_red_duty_is_repaired_before_owner_is_paged(tmp_path, escalation):
    i = RepairInstall(tmp_path)
    venture = i.repo("5-venture")
    (venture / "venture.yaml").write_text(
        "name: venture\nstage: growth\nnightshift: {enabled: true}\nroles:\n  cio:\n    agent: miles\n    cadences: {daily: [geo-research]}\n"
    )
    i.py(
        """import sys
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
        i.prior_night()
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
