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
    checkers = [j for j in jobs if "ledger_health.py" in str(j.get("cmd"))]
    assert checkers and all(j.get("on_fail") for j in checkers), (
        "daily verifier has no failure alert route"
    )
    assert all(j.get("schedule") for j in checkers), "checker is not scheduled"
    assert all("--report" in j["cmd"] and "--root" in j["cmd"] for j in checkers)
    import jobcheck
    artifact = tmp_path / "ledger-health.log"
    job = dict(checkers[0], artifacts=[dict(checkers[0]["artifacts"][0], path=str(artifact))])
    artifact.write_text(clean.stdout)
    assert jobcheck.check_job(job) == []
    artifact.write_text(failed.stdout)
    assert jobcheck.check_job(job), "broken-space report passed its scheduled contract"
    artifact.write_text("NOT CHECKED 1 space(s) could not be checked\n")
    assert jobcheck.check_job(job), "unverified ledger report passed its scheduled contract"
