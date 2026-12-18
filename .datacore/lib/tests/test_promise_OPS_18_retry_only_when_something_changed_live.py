"""Actual executor refusal, persisted retry block and independent job recheck."""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install
from _promise_repair import JobInstall


def test_blocked_runtime_is_not_called_again_before_known_reset(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    reset = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    i.run_cli(s, "You've hit your usage limit. Resets at " + reset, executor="hermes")
    assert (i.home / "called").exists()
    (i.home / "called").unlink()
    i.run_cli(s, "You've hit your usage limit. Resets at " + reset, executor="hermes")
    assert not (i.home / "called").exists(), (
        "unchanged blocked job invoked the runtime again"
    )
    assert not i.state(s)[0][tid].get("failures"), (
        "a run that never reached a model consumed a repair attempt"
    )
    block = Path(i.env["DATACORE_STATE"]) / "claim-access-block-miles.json"
    data = json.loads(block.read_text())
    data["last_failure"] = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    block.write_text(json.dumps(data))
    i.run_cli(s, "You've hit your usage limit. Resets at " + reset, executor="hermes")
    assert not (i.home / "called").exists(), (
        "six-hour probe ignored the later known reset"
    )


def test_repair_does_not_close_before_a_new_real_producer_result(tmp_path):
    i = JobInstall(tmp_path)
    assert i.verify().returncode == 1
    task = i.repair()
    i.ledger(i.space, "set", task["id"], "state=REVIEW", writer="miles@fixture")
    assert i.verify().returncode == 1 and i.repair()["state"] != "DONE"
    i.artifact.write_text("OK\n")
    assert i.verify().returncode == 0 and i.repair()["state"] == "DONE"
