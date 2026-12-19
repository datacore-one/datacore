"""OPS-1: "Every scheduled job is declared in one list, and each job's output is
checked daily; a missing or stale output alerts me."

Kind: deterministic (the verifier alerts on a missing / stale output) plus
production contract (the list really is complete: every job scheduled on the
box and on this mac appears in jobs/manifest.yaml, the verifier itself is
scheduled at least daily there, and every declared job carries a freshness
bound so "stale" is detectable at all).

Seeded failure: the verifier stops alerting on a missing or stale output (the
dispatcher is a no-op, or freshness is not checked), or a job is added to a
crontab / launchd without a manifest entry.
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
import time
from pathlib import Path

import pytest

import fleet_reach
import yaml

import alert_route
import jobcheck

LIB = Path(__file__).resolve().parents[1]
MANIFEST = LIB / "jobs" / "manifest.yaml"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]


def _run(tmp_path, monkeypatch, artifact: dict) -> tuple[int, list[str]]:
    from types import SimpleNamespace
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    jobs = [{
        "name": "fixture-job", "machine": "box", "schedule": "0 3 * * *",
        "cmd": "true", "on_fail": "telegram", "artifacts": [artifact],
    }]
    space = tmp_path / "space"
    (space / "ledger").mkdir(parents=True)
    sent: list[str] = []
    monkeypatch.setattr(alert_route, "send_telegram", lambda m, **k: sent.append(m) or True)
    # No agent to hand the repair to: the operator must be told.
    no_repairer = SimpleNamespace(
        person_on=lambda m: None,
        resident_agent=lambda m: None,
        repairer=lambda m: None,
        owner=lambda: "owner",
    )
    out = jobcheck.run(jobs, "box", space, no_repairer)
    return (1 if out["failing"] else 0), sent


def test_missing_output_alerts_me(tmp_path, monkeypatch):
    code, sent = _run(tmp_path, monkeypatch, {"path": str(tmp_path / "never-written.log"),
                                              "max_age_hours": 26})
    assert code != 0
    assert len(sent) == 1 and "fixture-job" in sent[0], sent


def test_stale_output_alerts_me(tmp_path, monkeypatch):
    out = tmp_path / "old.log"
    out.write_text("OK done\n")
    old = time.time() - 30 * 3600
    os.utime(out, (old, old))
    code, sent = _run(tmp_path, monkeypatch, {"path": str(out), "max_age_hours": 26})
    assert code != 0, "an output 30h old against a 26h bound is stale"
    assert len(sent) == 1 and "fixture-job" in sent[0], sent


def test_fresh_output_does_not_alert(tmp_path, monkeypatch):
    out = tmp_path / "fresh.log"
    out.write_text("OK done\n")
    code, sent = _run(tmp_path, monkeypatch, {"path": str(out), "max_age_hours": 26})
    assert code == 0 and sent == []


def test_every_declared_job_has_a_freshness_bound():
    """Without max_age_hours an output that stopped being written is never 'stale'."""
    jobs = yaml.safe_load(MANIFEST.read_text())["jobs"]
    unbounded = [f"{j['machine']}:{j['name']}" for j in jobs
                 if not any(a.get("max_age_hours") for a in j.get("artifacts") or [])]
    assert unbounded == [], f"jobs whose output can never be reported stale: {unbounded}"


# ── production: the list is the whole list ──────────────────────────────────

_SCRIPT = re.compile(r"([\w.-]+\.(?:sh|py))\b")
_TAG = re.compile(r"#\s*datacore-job:([\w.-]+)")
_VERIFIER = ("job_verify.py", "job_verify_notify.sh", "jobcheck.py")


def _declared(machine: str) -> tuple[set[str], str]:
    jobs = [j for j in yaml.safe_load(MANIFEST.read_text())["jobs"] if j["machine"] == machine]
    return {j["name"] for j in jobs}, "\n".join(j["cmd"] for j in jobs)


def _undeclared(lines: list[str], machine: str) -> list[str]:
    names, cmds = _declared(machine)
    missing = []
    for line in lines:
        scripts = _SCRIPT.findall(line)
        if any(s in _VERIFIER for s in scripts):
            continue  # the checker itself
        tag = _TAG.search(line)
        if tag:
            if tag.group(1) not in names:
                missing.append(line[:160])
            continue
        key = scripts[0] if scripts else line.split(None, 5)[-1][:60]
        if key not in cmds:
            missing.append(line[:160])
    return missing


def _cron_jobs(text: str) -> list[str]:
    return [l for l in text.splitlines()
            if l.strip() and not l.lstrip().startswith("#") and "=" not in l.split()[0]]


@pytest.mark.production
def test_every_box_cron_job_is_declared_and_verified_daily():
    # The box schedules jobs in two places (roster, fleet_reach): Winston's k3s pod
    # (its supercronic file) and the node's own crontab (backups, the fleet probe).
    lines = []
    for pl in fleet_reach.places("box"):
        cmd = fleet_reach.schedule_listing(pl) if pl.kind == "pod" else "crontab -l"
        try:
            out = fleet_reach.run_at(pl, cmd, timeout=30)
        except subprocess.TimeoutExpired:
            pytest.fail(f"could not read the box schedule ({pl.kind}, timeout) -- could not tell is not a pass")
        assert out.returncode == 0, f"could not read the box schedule ({pl.kind}): {out.stderr[-200:]}"
        lines += _cron_jobs(out.stdout)
    assert any("job_verify" in l or "jobcheck" in l for l in lines), "the verifier is not scheduled on the box"
    missing = _undeclared(lines, "box")
    assert missing == [], "box jobs scheduled but not in the manifest:\n" + "\n".join(missing)


@pytest.mark.production
def test_every_mac_datacore_job_is_declared_and_verified_daily():
    if not Path.home().joinpath("Library/LaunchAgents").is_dir():
        pytest.fail("not the mac: run this eval on the mac")
    lines = []
    out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=30)
    lines += [l for l in _cron_jobs(out.stdout) if ".datacore" in l]
    for p in sorted(Path.home().joinpath("Library/LaunchAgents").glob("*.plist")):
        try:
            d = plistlib.loads(p.read_bytes())
        except Exception:  # noqa: BLE001
            continue
        label = str(d.get("Label", p.stem))
        if not label.split(".")[1:2] == ["datacore"]:
            continue
        if "StartCalendarInterval" not in d and "StartInterval" not in d:
            continue  # a daemon, not a scheduled job
        args = " ".join(d.get("ProgramArguments") or [d.get("Program", "")])
        lines.append(f"launchd {label}: {args}")
    # Owner decision 2026-10-07: the mac runs no clock jobs; its verifier is a
    # join duty (trigger join|wake|arrival in the manifest), run by the
    # io.datacore.join launchd tick. That counts as scheduled -- but only while
    # the tick that runs it is itself scheduled. (Eval amended 2026-10-29 with
    # the owner's approval; it predated the decision.)
    from jobs.manifest import effective_doc
    verifier_duty = any(
        j.get("machine") == "mac" and j.get("trigger") in ("join", "wake", "arrival")
        and any(v in " ".join(str(j.get(k, "")) for k in ("cmd", "command", "name")).replace("-", "_")
                for v in ("job_verify", "jobcheck"))
        for j in (effective_doc(MANIFEST) or {}).get("jobs") or [])
    join_tick = any(l.startswith("launchd io.datacore.join:") and "visitor_join" in l for l in lines)
    assert any("job_verify" in l or "jobcheck" in l for l in lines) or (verifier_duty and join_tick), \
        "the verifier is not scheduled on the mac (no clock job, and no join duty run by a scheduled join tick)"
    missing = _undeclared(lines, "mac")
    assert missing == [], "mac jobs scheduled but not in the manifest:\n" + "\n".join(missing)
