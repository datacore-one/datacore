#!/usr/bin/env python3
"""Cross-machine peer checker watchdog (OPS-16).

Reads `job.verify` attestations across synced space logs and verifies that every
other scheduled machine's job checker has reported within `--max-age-hours`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import yaml

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.append(str(LIB))


def _load_manifest_jobs(manifest: Path) -> list[dict]:
    import jobcheck

    jobs, _ = jobcheck.load(manifest, manifest.with_name("manifest.local.yaml"))
    return jobs


def _job_machine_map(jobs: list[dict]) -> tuple[dict[str, str], list[str]]:
    by_job: dict[str, str] = {}
    machines: set[str] = set()
    for j in jobs:
        machine = str(j.get("machine") or "").strip()
        name = str(j.get("name") or "").strip()
        if machine:
            machines.add(machine)
            if name:
                by_job[name] = machine
    return by_job, sorted(machines, key=len, reverse=True)


def _owner_machine(job_name: str, by_job: dict[str, str], machines_desc: list[str]) -> str | None:
    if job_name in by_job:
        return by_job[job_name]
    for m in machines_desc:
        if job_name.startswith(f"{m}-"):
            return m
    return None


def _machine_last_seen(root: Path, now: float, by_job: dict[str, str], machines_desc: list[str]) -> dict[str, float]:
    import job_attestations as JA

    latest = JA.latest_jobs(root, now)
    by_machine: dict[str, float] = {}
    for jobs in latest.values():
        for job_name, att in jobs.items():
            machine = _owner_machine(job_name, by_job, machines_desc)
            if not machine:
                continue
            prev = by_machine.get(machine)
            if prev is None or att.timestamp > prev:
                by_machine[machine] = att.timestamp
    return by_machine


def check_peers(root: Path, manifest: Path, exclude: str, max_age_hours: float, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    jobs = _load_manifest_jobs(manifest)
    by_job, machines_desc = _job_machine_map(jobs)
    peers = sorted(m for m in machines_desc if m != exclude)
    if not peers:
        return {"ok": False, "error": "no peer machines found in manifest", "checked_at": now,
                "exclude": exclude, "stale": [], "peers": {}}
    seen = _machine_last_seen(root, now, by_job, machines_desc)
    stale: list[str] = []
    status: dict[str, dict] = {}
    for machine in peers:
        ts = seen.get(machine)
        age_h = None if ts is None else round((now - ts) / 3600.0, 2)
        fresh = age_h is not None and age_h <= max_age_hours
        status[machine] = {"fresh": fresh, "age_hours": age_h}
        if not fresh:
            stale.append(machine)
    return {"ok": not stale, "checked_at": now, "exclude": exclude, "stale": stale, "peers": status}


def _atomic_write_json(out: Path, report: dict) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=str(out.parent), prefix=out.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, out)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify peer machines' job checkers reported recently.")
    ap.add_argument("--root", default=os.environ.get("DATACORE_ROOT") or str(Path.home() / "Data"))
    ap.add_argument("--manifest", default=str(LIB / "jobs" / "manifest.yaml"))
    ap.add_argument("--exclude-machine", required=True)
    ap.add_argument("--max-age-hours", type=float, default=26.0)
    ap.add_argument("--out", default=str(Path.home() / ".datacore" / "state" / "peer-checker-watch.json"))
    args = ap.parse_args(argv)
    now = time.time()
    try:
        report = check_peers(Path(args.root), Path(args.manifest), args.exclude_machine, args.max_age_hours, now=now)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        report = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "checked_at": now,
                  "exclude": args.exclude_machine, "stale": [], "peers": {}}
    _atomic_write_json(Path(args.out).expanduser(), report)
    if not report["ok"]:
        msg = report.get("error") or ("peer checker stale/missing: " + ", ".join(report["stale"]))
        print(msg, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
