"""Canonical job-verification evidence shared by delegation and health views.

These are cooperative ledger attestations, not proof of OS identity. Invalid
or unreadable evidence is an explicit unknown; a filename is never a principal.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from actor_identity import base_writer, principal_of
from ledger.hlc import parse
from ledger.log import TELEMETRY_SUFFIX, CorruptLogError, read_events
from ledger.verify import verify_events


@dataclass(frozen=True)
class Attestation:
    hlc: str
    timestamp: float
    ok: bool


def _from_log(space, latest, ours, registry, now):
    """Job verifications a switched space's writers recorded in the task ledger's log."""
    import datetime
    import taskledger
    for entry in taskledger.log_entries(space):
        data = entry.get("data") or {}
        if entry.get("type") != "metric.attest" or data.get("metric") != "job.verify":
            continue
        actor = taskledger.actor(entry["writer"])
        job, ok, failures = data.get("job"), data.get("ok"), data.get("failures")
        if not (isinstance(job, str) and job.strip() and type(ok) is bool and isinstance(failures, list)
                and ok == (not failures)) or not ours(actor):
            raise CorruptLogError('invalid job verification evidence')
        timestamp = datetime.datetime.fromisoformat(entry["at"]).timestamp()
        if timestamp > now:
            continue
        name, _ = principal_of(actor, path=registry)
        if name is None:
            continue
        hlc = f"{int(timestamp * 1000):013d}.{int(entry['n']) % 10000:04d}.{actor}"
        jobs = latest.setdefault(name, {})
        previous = jobs.get(job)
        if previous is None or hlc > previous.hlc:
            jobs[job] = Attestation(hlc, timestamp, ok)


def latest_jobs(root: Path, now: float, *, registry: Path | None = None,
                principal: str | None = None) -> dict[str, dict[str, Attestation]]:
    """Latest eligible attestation per principal/contract across all chains.

    Future stamps cannot extend freshness. HLC counter orders same-millisecond
    observations; simultaneous contradictory observations conservatively fail.
    A malformed complete record raises, preserving the reader's unknown state.

    `principal` narrows the question to one principal: only that principal's
    chains are verified and only its attestations read. Asked about Data, a
    broken winston chain is not Data's evidence and must not answer for it
    (2026-11-26: two unregistered key rotations made every delegated item read
    `assignee_absent`). Its own broken evidence still raises.
    """
    def _owner(writer: str) -> str | None:
        try:
            return principal_of(writer, path=registry)[0]
        except ValueError:
            return None

    def _ours(writer: str) -> bool:
        return principal is None or _owner(writer) == principal

    latest: dict[str, dict[str, Attestation]] = {}
    broken: set[tuple[Path, str]] = set()
    broken_owners: set[str | None] = set()
    intact_owners: set[str | None] = set()
    collected: list[tuple[Path, list]] = []
    root = Path(root)
    spaces = [root, *sorted(p for p in root.glob('[0-9]*-*') if p.is_dir())]  # 10-… too (SPC-9)
    for space in spaces:
        # A HUB space's evidence is what admission lets in (Codex round 5, C6):
        # an unsigned or foreign line in a writer's file is not an attestation.
        # A space without a hub reads exactly as before.
        from ledger.hub import HubError, authoritative_events
        import taskledger
        if taskledger.switched(space):  # phase E: frozen history read as it lies, new evidence from the log
            _from_log(space, latest, _ours, registry, now)
        try:
            if taskledger.switched(space):  # the frozen history, read as the migration read it (on a copy)
                import tempfile
                import taskledger_migrate
                events, kw = [], {}
                if (Path(space) / '.datacore' / 'events').is_dir():  # a space switched with no old ledger has none
                    with tempfile.TemporaryDirectory() as tmp:
                        taskledger_migrate.copy_old(Path(space), Path(tmp))
                        events, kw = authoritative_events(Path(tmp), read_events(Path(tmp)))
            else:
                events, kw = authoritative_events(space, read_events(space))
        except (HubError, ValueError) as exc:
            raise CorruptLogError(f'{space.name}: the hub authority does not verify ({exc})') from exc
        # ... and a reversed or refused record is no evidence (Codex round 6, N4).
        from ledger.finality import effective_events
        evidence = effective_events(events, kw)
        chains: dict[str, list] = {}
        for event in events:
            chains.setdefault(event.log, []).append(event)
        # The voids already in the history are part of how a chain verifies
        # (ledger.finality, the rule `verify` and `chain_problems` use). Without
        # them, events the owner cancelled in September -- 6-meridian miles seq
        # 21140-21141, 5-plur tris seq 5 -- read as a broken chain for ever.
        # The one correction rule, with the same hub inputs effective_events
        # uses below, so a hub space's reversals are judged identically.
        from ledger import finality
        space_voids = finality.resolve(
            events, lease_grantors=(kw or {}).get("lease_grantors"),
            reversers=(kw or {}).get("reversers"),
            legacy_reversals=(kw or {}).get("legacy_reversals")).voids
        # ONLY CHAINS THAT CARRY EVIDENCE ARE VERIFIED. An attestation is only
        # trustworthy if its own chain verifies -- that is the guarantee, and it
        # is kept exactly. A chain carrying NO attestation contributes nothing
        # to this answer, so its integrity is a different question with a
        # different owner (`v2_verify`'s hash-chain check, which does report it).
        #
        # Verifying all of them made this a full-fleet integrity scan run inline
        # on every item.create that names an assignee, and it had both costs a
        # reader would care about. It was SLOW: 39s of a 47s create on a 68-log
        # installation, once per created item, growing for ever. And it was
        # FRAGILE in a way that pointed at the wrong thing: one event in
        # 5-plur/tris.jsonl whose payload no longer matched its hash made this
        # raise, `absent()` caught that and reported EVERY principal absent, and
        # every delegated item was stamped `assignee_absent` -- an alarm that is
        # always on for a reason unrelated to whether anyone had been heard
        # from. Measured 2026-09-18: 10 of 68 logs carry any attestation.
        for log_name, chain in chains.items():
            if not any(event.type == 'metric.attest' for event in chain):
                continue
            if not _ours(base_writer(log_name.removesuffix(TELEMETRY_SUFFIX))):
                continue
            # read_events sorts by HLC. Recover physical chain order by seq;
            # malformed types and missing/duplicate links are not evidence.
            if any(type(event.seq) is not int for event in chain):
                raise CorruptLogError('invalid event sequence')
            chain.sort(key=lambda event: event.seq)
            owner = _owner(base_writer(log_name.removesuffix(TELEMETRY_SUFFIX)))
            if verify_events(list(enumerate(chain, 1)), voids=space_voids, log=log_name):
                broken.add((space, log_name))
                broken_owners.add(owner)
            else:
                intact_owners.add(owner)
        collected.append((space, evidence))
    # A principal whose evidence chains ALL fail is unknown, and the reader is
    # told (the guarantee). One whose other evidence chain verifies is answered
    # from that chain alone; the broken chain's attestations are dropped, never
    # trusted (owner decision 2026-11-28: winston's main log holds one record
    # from 2026-11-05 signed with a foreign key, voids are retired and a
    # forward correction does not repair a signature, so that chain can never
    # verify again). The broken chain itself stays `v2_verify`'s to report.
    if broken_owners - intact_owners:
        raise CorruptLogError('invalid verification event chain')
    for space, evidence in collected:
        for event in evidence:
            if event.type != 'metric.attest':
                continue
            if (space, event.log) in broken:
                continue
            if not _ours(event.actor):
                continue
            payload = event.payload
            if not isinstance(payload, dict):
                raise CorruptLogError('metric attestation payload is not an object')
            if payload.get('metric') != 'job.verify':
                continue
            try:
                ms, counter, writer = parse(event.hlc)
                job, ok, failures = payload.get('job'), payload.get('ok'), payload.get('failures')
                valid = (isinstance(job, str) and bool(job.strip()) and type(ok) is bool
                         and isinstance(failures, list) and all(isinstance(f, str) for f in failures)
                         and ok == (not failures) and 0 <= ms < 10**13 and 0 <= counter <= 9999
                         and event.hlc == f"{ms:013d}.{counter:04d}.{writer}"
                         and writer == event.actor
                         and base_writer(event.log.removesuffix(TELEMETRY_SUFFIX)) == base_writer(event.actor))
                if not valid:
                    raise ValueError('invalid job verification evidence')
            except (ValueError, TypeError, AttributeError, OverflowError) as exc:
                raise CorruptLogError('invalid job verification evidence') from exc
            timestamp = ms / 1000
            if timestamp > now:
                continue
            name, _ = principal_of(event.actor, path=registry)
            if name is None:
                continue
            jobs = latest.setdefault(name, {})
            previous = jobs.get(job)
            if previous is None or event.hlc > previous.hlc:
                jobs[job] = Attestation(event.hlc, timestamp, ok)
            elif event.hlc == previous.hlc and not ok:
                jobs[job] = Attestation(event.hlc, timestamp, False)
    return latest
