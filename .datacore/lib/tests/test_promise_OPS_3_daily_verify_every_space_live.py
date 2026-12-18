"""Restored promise through real current callers and isolated persisted state."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB


def test_scheduled_ledger_checker_names_any_broken_space(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("12-twelve")
    i.add(a)
    i.add(b)
    clean = i.process(
        [sys.executable, LIB / "ledger_health.py", "--root", i.root, "--report"]
    )
    assert "OK 2 space(s) verified" in clean.stdout
    with next((b / "ledger").glob("*.jsonl")).open("a") as h:
        h.write("{broken\n")
    failed = i.process(
        [sys.executable, LIB / "ledger_health.py", "--root", i.root, "--report"],
        check=False,
    )
    assert (
        failed.returncode == 1
        and "12-twelve: broken" in failed.stdout
        and "1-one: ok" in failed.stdout
    )
    import yaml

    jobs = yaml.safe_load((LIB / "jobs/manifest.yaml").read_text())["jobs"]
    checkers = [j for j in jobs if "v2_verify_run.sh" in str(j.get("cmd"))]
    assert checkers and all(j.get("on_fail") for j in checkers), (
        "daily verifier has no failure alert route"
    )
    assert all(j.get("schedule") for j in checkers), "checker is not scheduled"
    wrapper = (LIB / "v2_verify_run.sh").read_text()
    assert '"$LIB/v2_verify.py"' in wrapper
    observed = i.py(
        "import dataclasses,json; import v2_verify as V; r=V.Report(); V.check_ledger(r,False); "
        "print(json.dumps([dataclasses.asdict(c) for c in r.checks]))"
    )
    import json

    rows = json.loads(observed.stdout)
    assert rows and rows[0]["ok"] is False and "12-twelve" in str(rows), rows
