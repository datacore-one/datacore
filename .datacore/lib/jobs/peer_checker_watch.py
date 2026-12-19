#!/usr/bin/env python3
"""Cross-machine peer checker watchdog (OPS-16).

Reads `job.verify` attestations across synced space logs and verifies that every
other scheduled machine's job checker has reported within `--max-age-hours`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.append(str(LIB))

_CHECKER_CMD = re.compile(r"job_verify(_notify)?\.(py|sh)\b")


def _peer_machines(manifest: Path, exclude: str) -> list[str]:
    doc = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
    machines = {
        str(j["machine"])
        for j in doc.get("jobs") or []
        if isinstance(j, dict) and j.get("machine") and _CHECKER_CMD.search(str(j.get("cmd", "")))
    }
    return sorted(m for m in machines if m != exclude)


def _machine_last_seen(root: Path, now: float) -> dict[str, float]:
    import job_attestations as JA

    latest = JA.latest_jobs(root, now)
    by_machine: dict[str, float] = {}
    for jobs in latest.values():
        for job_name, att in jobs.items():
            machine = job_name.split("-", 1)[0]
            prev = by_machine.get(machine)
            if prev is None or att.timestamp > prev:
                by_machine[machine] = att.timestamp
    return by_machine


def check_peers(root: Path, manifest: Path, exclude: str, max_age_hours: float, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    peers = _peer_machines(manifest, exclude)
    seen = _machine_last_seen(root, now)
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify peer machines' job checkers reported recently.")
    ap.add_argument("--root", default=os.environ.get("DATACORE_ROOT") or str(Path.home() / "Data"))
    ap.add_argument("--manifest", default=str(LIB / "jobs" / "manifest.yaml"))
    ap.add_argument("--exclude-machine", required=True)
    ap.add_argument("--max-age-hours", type=float, default=26.0)
    ap.add_argument("--out", default=str(Path.home() / ".datacore" / "state" / "peer-checker-watch.json"))
    args = ap.parse_args(argv)
    report = check_peers(Path(args.root), Path(args.manifest), args.exclude_machine, args.max_age_hours)
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not report["ok"]:
        print("peer checker stale/missing: " + ", ".join(report["stale"]), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
