"""OPS-15: new jobs receive their full freshness window before being judged.

The first observed list is already established and must be judged immediately.
A job added afterward has 26 hours to run; at 27 hours stale output must fail.
Use the real jobcheck.run and ledger verdicts, including its persistent state.
"""
import json
import os
import time
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_repair import JobInstall


def _run(i, names, now):
    template = json.loads(i.manifest.read_text())["jobs"][0]
    template["artifacts"][0]["max_age_hours"] = 26
    jobs = [{**template, "name": name} for name in names]
    i.manifest.write_text(json.dumps({"jobs": jobs}))
    source = """import json,sys
from pathlib import Path
import jobcheck as J, taskledger as L
p=Path(sys.argv[1]); space=Path(sys.argv[2])
before=len(list(L.log_entries(space)))
summary=J.run(J.load_list(p)[0], 'box', space, J.LiveRoster(), now=float(sys.argv[3]), manifest=p)
print(json.dumps({'summary':summary, 'events':list(L.log_entries(space))[before:]}))
"""
    result = i.py(source, str(i.manifest), str(i.space), str(now))
    return json.loads(result.stdout)


def _failures(result):
    return {e["data"]["job"] for e in result["events"]
            if e["type"] == "metric.attest" and e["data"].get("metric") == "job.verify" and not e["data"]["ok"]}


def _install(tmp_path):
    i, now = JobInstall(tmp_path), time.time()
    i.artifact.write_text("OK\n")
    os.utime(i.artifact, (now - 70 * 3600, now - 70 * 3600))
    return i, now


def test_a_job_declared_after_the_verifier_started_is_not_failed_before_its_window(tmp_path):
    i, now = _install(tmp_path)
    assert _failures(_run(i, ["existing-job"], now)) == {"existing-job"}
    result = _run(i, ["existing-job", "brand-new-job"], now + 60)
    assert _failures(result) == {"existing-job"}, result
    explanation = " ".join(result["summary"]["lines"]).lower()
    assert "brand-new-job" in explanation and "first" in explanation, result
    assert _failures(_run(i, ["existing-job", "brand-new-job"], now + 25.99 * 3600)) == {"existing-job"}


def test_the_window_ends_and_the_new_job_is_judged(tmp_path):
    i, now = _install(tmp_path)
    _run(i, ["existing-job"], now)
    _run(i, ["existing-job", "brand-new-job"], now + 60)
    assert _failures(_run(i, ["existing-job", "brand-new-job"], now + 27 * 3600)) == {"existing-job", "brand-new-job"}
