"""Unit tests for Step-13 job contracts, reporting, alerting, and DIP-0018 broker checks."""
from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import job_alerts  # noqa: E402
import job_report  # noqa: E402
import jobcheck  # noqa: E402
from jobs import fix_check  # noqa: E402


def test_job_report_collect_failed_units_ok_and_error():
    ok_proc = types.SimpleNamespace(returncode=0, stdout="alpha.service loaded failed failed Alpha\n", stderr="")
    units = job_report.collect_failed_units(run_cmd=lambda *a, **k: ok_proc)
    assert len(units) == 1 and units[0]["id"] == "unit:alpha.service"

    err_proc = types.SimpleNamespace(returncode=1, stdout="", stderr="dbus unavailable")
    err_units = job_report.collect_failed_units(run_cmd=lambda *a, **k: err_proc)
    assert err_units[0]["id"] == "units-unreadable"
    assert "could not tell" in err_units[0]["evidence"]


def test_job_report_reconcile_recheck_and_fragment(tmp_path):
    swept = [
        {"id": "unit:a", "kind": "unit", "title": "a failed"},
        {"id": "unit:b", "kind": "unit", "title": "b failed"},
        {"id": "job:c", "kind": "job", "title": "c failed"},
    ]
    current = [
        {"id": "unit:a", "kind": "unit"},
        {"id": "units-unreadable", "kind": "check"},
    ]
    repaired, unknown, failing = job_report.reconcile_recheck(
        swept, current, {"unit": "units-unreadable", "job": "jobs-unreadable"},
    )
    assert [f["id"] for f in failing] == ["unit:a"]
    assert [f["id"] for f in unknown] == ["unit:b"] and unknown[0]["could_not_tell"] is True
    assert [f["id"] for f in repaired] == ["job:c"]

    frag = job_report.write_repairs_fragment("2026-12-19", repaired, failing, [], tmp_path)
    doc = json.loads(frag.read_text(encoding="utf-8"))
    assert doc["schema_version"] == 1 and doc["date"] == "2026-12-19"
    assert [f["id"] for f in doc["repaired"]] == ["job:c"]
    import pytest
    with pytest.raises(ValueError):
        job_report.write_repairs_fragment("../escape", [], [], [], tmp_path)


def test_job_report_plan_nightly_batch_caps_at_ten_and_reuses():
    found = [{"id": f"f-{i}"} for i in range(15)] + [{"id": "f-3"}]
    delegated, excess = job_report.plan_nightly_batch(
        found,
        earlier_handed={"f-0", "f-1"},
        existing_open={"f-2": "task-existing"},
        cap=10,
    )
    assert len(delegated) == 11  # 2 earlier + 1 existing_open + 8 remaining cap (dup f-3 ignored)
    assert any(d["id"] == "f-2" and d["item"] == "task-existing" and d["reused"] for d in delegated)
    assert len(excess) == 4
    assert all(e["over_budget"] and e["item"] == "" and "person" in e["needs"] for e in excess)


def test_job_report_collect_undelivered_classifies_transport_vs_code(tmp_path):
    log = tmp_path / "undelivered.jsonl"
    log.write_text(
        "\n".join([
            json.dumps({"at": "2026-12-19T05:00:00Z", "sender": "old", "reason": "URLError: timed out"}),
            json.dumps({"at": "2026-12-19T12:00:00Z", "sender": "bot-net", "reason": "exception: URLError timed out"}),
            json.dumps({"at": "2026-12-19T13:00:00Z", "sender": "bot-code", "reason": "exception: KeyError('chat_id')"}),
        ]) + "\n",
        encoding="utf-8",
    )
    since = job_report._parse_ts("2026-12-19T06:00:00Z")
    items = {x["sender"]: x for x in job_report.collect_undelivered(log, since)}
    assert set(items) == {"bot-net", "bot-code"}
    assert items["bot-net"]["kind"] == "delivery" and items["bot-net"]["evidence"]
    assert items["bot-net"]["code"] is False and items["bot-net"]["item"] == ""
    assert items["bot-code"]["code"] is True


def test_job_alerts_dedup_clear_and_withheld_scan(tmp_path):
    state = tmp_path / "esc.json"
    assert job_alerts.should_escalate_once(state, "job-a", "fp1") is True
    assert job_alerts.should_escalate_once(state, "job-a", "fp1") is False
    job_alerts.clear_escalation(state, "job-a")
    assert job_alerts.should_escalate_once(state, "job-a", "fp1") is True

    assert job_alerts.withheld_due({"first_failed_time": 100.0}, now=100.0 + 90000.0) is True
    assert job_alerts.withheld_due({"first_failed_time": True}, now=90000.0) is False
    assert job_alerts.withheld_due({"first_failed_time": 100.0, "last_alerted": "2026-12-19"}, now=100.0 + 90000.0) is False

    import taskledger as L
    space = tmp_path / "space"
    (space / ".datacore").mkdir(parents=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n", encoding="utf-8")
    led = L.Ledger(space, "tester@host")
    tid, _ = led.ensure("Repair demo", key="repair:demo", state="WAITING", job="demo",
                        machine="srv", waiting_for="usage limit")
    due = job_alerts.scan_withheld_repairs(space, now=4_000_000_000.0, window_s=3600.0)
    assert len(due) == 1 and due[0]["id"] == tid and due[0]["job"] == "demo"


def test_fix_check_manifest_paths_and_recovered_since(tmp_path):
    assert "lib/jobcheck.py" in fix_check.MANIFEST_PATHS
    assert "lib/taskrun.py" in fix_check.MANIFEST_PATHS
    assert "jobs/manifest.local.yaml" in fix_check.MANIFEST_PATHS

    import taskledger as L
    root = tmp_path / "Data"
    space = root / "0-personal"
    (space / ".datacore").mkdir(parents=True)
    (space / ".datacore" / "ledger-phase").write_text("taskledger\n", encoding="utf-8")
    merged_before = fix_check._hlc_ms("2020-01-01T00:00:00Z")
    merged_future = fix_check._hlc_ms("2099-01-01T00:00:00Z")
    assert fix_check._recovered_since(root, "demo-job", merged_before) is False
    L.Log(space, "jobcheck@srv").write("metric.attest", {"metric": "job.verify", "job": "demo-job", "ok": True})
    assert fix_check._recovered_since(root, "demo-job", merged_before) is True
    assert fix_check._recovered_since(root, "demo-job", merged_future) is False


def test_jobcheck_pr_open_rejects_judge_and_empty_files(monkeypatch):
    for files_payload in ([{"path": ".datacore/lib/jobcheck.py"}], [], None):
        def fake_run(cmd, _payload=files_payload, **kwargs):
            if cmd[:3] == ["gh", "pr", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([{"number": 7}]), stderr="")
            if cmd[:3] == ["gh", "pr", "view"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"files": _payload}), stderr="")
            raise AssertionError(cmd)

        monkeypatch.setattr(jobcheck.subprocess, "run", fake_run)
        assert jobcheck._pr_open_for_task("task-123") is False


def test_jobcheck_local_manifest_on_fresh_install_skips_tracked_fleet_jobs(tmp_path, monkeypatch):
    root = tmp_path / "Data"
    jobs_dir = root / ".datacore" / "lib" / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "manifest.yaml").write_text(
        "jobs:\n- {name: fleet-job, machine: box, artifacts: [{path: /x}]}\n", encoding="utf-8",
    )
    (jobs_dir / "manifest.local.yaml").write_text(
        "jobs:\n- {name: own-job, machine: laptop, artifacts: [{path: /y}]}\n", encoding="utf-8",
    )
    monkeypatch.setattr(jobcheck, "ROOT", root)
    monkeypatch.setenv("DATACORE_ROOT", str(root))
    _, jobs, _ = jobcheck._load_default_jobs()
    assert [j["name"] for j in jobs] == ["own-job"]


def test_dip_0018_secrets_scanner_and_redactor():
    """DIP-0018 conformance: high-entropy tokens are detected by scanner and masked by redactor."""
    import secret_redact
    from algos.secrets_scan import find_high_entropy_tokens

    fake_token = "ghp" + "_" + "9xK2mP7qR4vT8wZ1bN5cD3fG6hJ0kL2mN4pQ"
    hits = find_high_entropy_tokens(f"export TOKEN={fake_token}\n")
    assert hits, "DIP-0018 scanner must detect high-entropy credential tokens"
    redacted = secret_redact.redact(f"Authorization: Bearer {fake_token}\n")
    assert fake_token not in redacted


def test_job_verify_delegate_repair_contract_matches_jobcheck_check(tmp_path, monkeypatch):
    """Repairs filed by job_verify._delegate_repair hash the full manifest entry so check passes."""
    from types import SimpleNamespace
    import job_verify
    import taskledger as L

    root = tmp_path / "Data"
    space = root / "0-personal"
    (space / L.MARKER).parent.mkdir(parents=True, exist_ok=True)
    (space / L.MARKER).write_text("taskledger\n", encoding="utf-8")
    artifact = tmp_path / "ok.log"
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        f"jobs:\n"
        f"- name: sample-job\n"
        f"  machine: worker-a\n"
        f"  schedule: hourly\n"
        f"  artifacts:\n"
        f"  - path: {artifact}\n"
        f"    max_age_hours: 24\n",
        encoding="utf-8",
    )

    class StubRoster:
        def person_on(self, _m):
            return None
        def resident_agent(self, _m):
            return "agent-a"
        def repairer(self, _m):
            return "agent-b"
        def owner(self):
            return "owner"

    monkeypatch.setattr(job_verify, "DATACORE_ROOT", root)
    monkeypatch.setattr(job_verify, "_ACTIVE_MANIFEST", manifest)
    monkeypatch.setattr(jobcheck, "LiveRoster", StubRoster)
    monkeypatch.setattr(jobcheck, "home_space", lambda *_a, **_kw: space)

    job = SimpleNamespace(name="sample-job", machine="worker-a", repair="agent", delegate=True)
    state, detail = job_verify._delegate_repair(job, ["missing artifact"], {})
    assert state == "delegated", detail

    tasks, _ = L.state_of(space)
    task = next(iter(tasks.values()))
    raw_jobs, _ = jobcheck.load_list(manifest)
    assert task["contract"] == jobcheck.contract(raw_jobs[0])
    assert f"--manifest {manifest}" in task["check"]

    artifact.write_text("fresh\n", encoding="utf-8")
    assert jobcheck.check_repair(raw_jobs, "sample-job", "worker-a", task["contract"]) == 0


def test_jobcheck_dry_run_and_failed_delivery_never_consume_alerts(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import taskledger as L

    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    space = tmp_path / "space"
    (space / "ledger").mkdir(parents=True)
    led = L.Ledger(space, "miles@worker")
    led.ensure("Repair paused-job: failing on box", key="repair:paused-job", state="WAITING",
               waiting_for="usage limit", assignee="miles", job="paused-job", machine="box")
    jobs = [{"name": "paused-job", "machine": "box", "on_fail": "telegram",
             "artifacts": [{"path": str(tmp_path / "missing.log")}]}]
    roster = SimpleNamespace(person_on=lambda m: None, resident_agent=lambda m: "winston",
                             repairer=lambda m: "miles", owner=lambda: "owner")
    t0 = 1_800_000_000.0
    # 1. Dry run must never create or mutate withheld state
    jobcheck.run(jobs, "box", space, roster, now=t0, dry=True, send_fn=lambda *_: True)
    assert not (tmp_path / "state" / "job-withheld-alerts.json").exists()
    # 2. First non-dry run records first_failed_time
    jobcheck.run(jobs, "box", space, roster, now=t0, send_fn=lambda *_: True)
    # 3. Past 24h dry run must NOT consume the one-shot alert
    jobcheck.run(jobs, "box", space, roster, now=t0 + 90000.0, dry=True, send_fn=lambda *_: True)
    # 4. Past 24h failed delivery must NOT consume the one-shot alert
    out_fail = jobcheck.run(jobs, "box", space, roster, now=t0 + 90000.0, send_fn=lambda *_: False)
    assert out_fail["alerts"] == []
    # 5. Next run with working delivery DOES deliver once, and subsequent run does not repeat
    out_ok = jobcheck.run(jobs, "box", space, roster, now=t0 + 93600.0, send_fn=lambda *_: True)
    assert len(out_ok["alerts"]) == 1
    out_dup = jobcheck.run(jobs, "box", space, roster, now=t0 + 97200.0, send_fn=lambda *_: True)
    assert out_dup["alerts"] == []


def test_jobcheck_person_owned_job_gets_daily_reminders(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    space = tmp_path / "space"
    (space / "ledger").mkdir(parents=True)
    jobs = [{"name": "host-job", "machine": "box", "repair": "host", "on_fail": "telegram",
             "artifacts": [{"path": str(tmp_path / "missing.log")}]}]
    roster = SimpleNamespace(person_on=lambda m: None, resident_agent=lambda m: "winston",
                             repairer=lambda m: "miles", owner=lambda: "owner")
    t0 = 1_800_000_000.0
    sent: list[str] = []
    # Day 0: files TODO task for owner + alerts once
    jobcheck.run(jobs, "box", space, roster, now=t0, send_fn=lambda ch, msg: sent.append(msg) or True)
    assert len(sent) == 1
    # Same day (+1h): suppressed by 24h cooldown
    jobcheck.run(jobs, "box", space, roster, now=t0 + 3600.0, send_fn=lambda ch, msg: sent.append(msg) or True)
    assert len(sent) == 1
    # Day 1 (+24h): reminded even though repair task already exists in TODO
    jobcheck.run(jobs, "box", space, roster, now=t0 + 86400.0, send_fn=lambda ch, msg: sent.append(msg) or True)
    assert len(sent) == 2


def test_job_report_validates_day_and_keeps_idless_findings(tmp_path):
    with pytest.raises(ValueError):
        job_report.sweep(state_dir=tmp_path / "s", findings_fn=lambda: [], delegate_fn=lambda *_: "", day="../bad")
    with pytest.raises(ValueError):
        job_report.recheck(state_dir=tmp_path / "s", fragments_dir=tmp_path / "f", findings_fn=lambda: [], day="../bad")
    merged = job_report._merge_still_failing(
        [{"title": "a"}],
        [{"title": "b"}],
        [{"title": "c"}],
    )
    assert [m["title"] for m in merged] == ["a", "b", "c"]
