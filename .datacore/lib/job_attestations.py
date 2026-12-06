"""Canonical job-verification evidence shared by health views (the reliability scoreboard).

Each host's verifier records `metric.attest {metric: job.verify, job, ok, failures}` in a space's task-ledger log
(taskledger.Log, under its own writer). These are cooperative records, not proof of OS identity. Invalid evidence is
an explicit unknown (InvalidEvidence); a writer that belongs to no principal is nobody's evidence.

The old ledger's frozen history (.datacore/events) is no longer read: it went with the old ledger on 6 December 2026.
"""
from __future__ import annotations

import datetime
from dataclasses import dataclass
from pathlib import Path

from actor_identity import principal_of


class InvalidEvidence(ValueError):
    """A complete job-verification record that is malformed: the reader cannot tell, so it must say so."""


@dataclass(frozen=True)
class Attestation:
    hlc: str          # an ordering key: zero-padded milliseconds, the entry's number, the writer's actor
    timestamp: float
    ok: bool


def _from_log(space: Path, latest: dict, registry: Path | None, now: float) -> None:
    """Job verifications the space's writers recorded in the task ledger's log."""
    import taskledger
    for entry in taskledger.log_entries(space):
        data = entry.get("data") or {}
        if entry.get("type") != "metric.attest" or data.get("metric") != "job.verify":
            continue
        actor = taskledger.actor(entry["writer"])
        job, ok, failures = data.get("job"), data.get("ok"), data.get("failures")
        if not (isinstance(job, str) and job.strip() and type(ok) is bool and isinstance(failures, list)
                and all(isinstance(f, str) for f in failures) and ok == (not failures)):
            raise InvalidEvidence(f"{Path(space).name}: invalid job verification evidence from {entry['writer']}")
        try:
            timestamp = datetime.datetime.fromisoformat(entry["at"]).timestamp()
        except (TypeError, ValueError) as exc:
            raise InvalidEvidence(f"{Path(space).name}: a job verification with no readable time") from exc
        if timestamp > now:  # a future stamp cannot extend freshness
            continue
        name, _ = principal_of(actor, path=registry)
        if name is None:
            continue
        hlc = f"{int(timestamp * 1000):013d}.{int(entry['n']) % 10000:04d}.{actor}"
        jobs = latest.setdefault(name, {})
        previous = jobs.get(job)
        if previous is None or hlc > previous.hlc:
            jobs[job] = Attestation(hlc, timestamp, ok)
        elif hlc == previous.hlc and not ok:  # simultaneous contradictory observations conservatively fail
            jobs[job] = Attestation(hlc, timestamp, False)


def latest_jobs(root: Path, now: float, *, registry: Path | None = None) -> dict[str, dict[str, Attestation]]:
    """Latest attestation per principal and contract across every space's log under `root` (10-... too, SPC-9).

    Raises InvalidEvidence for a malformed complete record, so the reader shows unknown rather than a guess.
    """
    latest: dict[str, dict[str, Attestation]] = {}
    root = Path(root)
    for space in [root, *sorted(p for p in root.glob("[0-9]*-*") if p.is_dir())]:
        _from_log(space, latest, registry, now)
    return latest
