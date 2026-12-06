#!/usr/bin/env python3
"""Read-only, content-free ledger verification for installed runtime clients."""
from __future__ import annotations

import threading
import signal
import contextlib
import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import sys
import datetime
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ledger.log import TELEMETRY_DIR
from ledger.verify import verify_log, _rewind_problems, verdict_of
from spaces import discover_spaces


def _files(directory, suffix):
    if directory.resolve() != directory.absolute():
        raise ValueError('ledger directory crosses its space')
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return []
    if directory.is_symlink():
        raise ValueError('ledger directory is an alias')
    return sorted(path for path in entries if path.name.endswith(suffix))


def verify_chain(path, registry_path=None):
    """One log's classified problems, from the one verifier (incremental)."""
    return list(verify_log(path, registry_path=registry_path, incremental=True).problems)


def _verify_file(path, registry):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('ledger entry is not regular')
        # An active append is not proof of a broken chain. Report unverified
        # instead of waiting indefinitely or parsing a writer's partial record.
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if registry.resolve() != registry.absolute():
            raise ValueError('verification registry crosses its installation')
        # The one verifier (ledger.verify, Phase 2 V2): the CLI, the relay
        # guard, the seal and the checkpoint judge the same events the same
        # way. A problem this machine cannot judge (a writer whose verify key
        # it lacks, an unreadable witness) is unverified, never broken (V5).
        problems = verify_chain(path, registry_path=registry) + _rewind_problems(path)
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError('ledger changed during verification')
        verdict = verdict_of(problems)
        if verdict == 'unknown':
            raise ValueError('ledger could not be judged on this machine')
        return verdict == 'ok'
    finally:
        os.close(fd)


#: Seconds the check may spend before it stops starting new spaces. The MCP
#: server's datacore_status runs this inside a 30 s call limit (promise MOD-7);
#: with no verified-prefix markers (a fresh install, a cleared state folder) a
#: full verify took over two minutes and the tool answered nothing at all.
DEFAULT_BUDGET_S = float(os.environ.get("DATACORE_LEDGER_HEALTH_BUDGET_S") or 20)


class _OutOfTime(Exception):
    pass


@contextlib.contextmanager
def _stop_after(seconds):
    """Stop the work inside after `seconds`. Only where a timer can interrupt it
    (the main thread of a POSIX process); elsewhere the work runs to its end and
    the budget is looked at between logs, as before."""
    usable = (seconds is not None and hasattr(signal, 'setitimer')
              and threading.current_thread() is threading.main_thread())
    if not usable:
        yield
        return

    def _ring(_signum, _frame):
        raise _OutOfTime()
    previous = signal.signal(signal.SIGALRM, _ring)
    signal.setitimer(signal.ITIMER_REAL, max(seconds, 0.05))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def check(root, per_space=None, budget_s=None):
    """Content-free verdict over every space's ledger.

    `per_space` (a list) receives one (space name, ok | broken | could not check)
    per space with a ledger -- for the `--report` mode, never in the JSON.

    `budget_s` bounds the work: once spent, every space not yet started is
    unverified (reason `time-budget`), never verified. What was verified leaves
    its markers, so the next call goes further. None checks everything.
    """
    started = time.monotonic()
    out_of_time = False
    result = {'version': 1, 'ok': None, 'spaces_verified': 0,
              'spaces_broken': 0, 'spaces_unverified': 0, 'reason': 'no-ledger'}
    note = per_space.append if per_space is not None else (lambda row: None)
    root = Path(root)
    if not root.is_absolute() or not root.is_dir():
        return dict(result, reason='discovery-unverified')
    root = root.resolve()
    try:
        spaces = discover_spaces(root, reject_aliases=True, reject_invalid=True)
    except (OSError, ValueError):
        return dict(result, reason='discovery-unverified')
    for space in spaces:
        if budget_s is not None and (out_of_time or time.monotonic() - started > budget_s):
            out_of_time = True
            result['spaces_unverified'] += 1
            note((space.path.name, 'could not check'))
            continue
        import taskledger
        if taskledger.switched(space.path):  # the task ledger's one check (phase E): eight checkers became this
            try:
                problems = taskledger.check(space.path)
            except (OSError, ValueError):
                result['spaces_unverified'] += 1
                note((space.path.name, 'could not check'))
                continue
            result['spaces_broken' if problems else 'spaces_verified'] += 1
            week = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)).isoformat()
            warned = [e["data"].get("text", "") for e in taskledger.log_entries(space.path)
                      if e["type"] == "warning" and str(e.get("at", "")) >= week]  # a warning stops nothing
            note((space.path.name, 'broken' if problems else 'ok' if not warned else
                  f"ok; {len(warned)} warning{'s' if len(warned) > 1 else ''} this week: {warned[-1]}"))
            continue
        events = space.path / '.datacore/events'
        witnesses = space.path / '.datacore/state/seq-hwm'
        # Task logs and the per-space telemetry logs (decision 3): both history.
        telemetry = space.path / '.datacore' / TELEMETRY_DIR
        try:
            files, marks = _files(events, '.jsonl'), _files(witnesses, '.seq')
            t_files, t_marks = _files(telemetry, '.jsonl'), _files(witnesses / TELEMETRY_DIR, '.seq')
            if any(path.is_symlink() or not path.is_file() for path in marks + t_marks):
                raise ValueError('ledger witness is not a regular local file')
            if not events.exists() and not marks:
                continue
            unverified = bool({p.stem for p in marks} - {p.stem for p in files}
                              or {p.stem for p in t_marks} - {p.stem for p in t_files})
            files = files + t_files
            broken = False
            for path in files:
                if budget_s is not None and time.monotonic() - started > budget_s:
                    # Out of time inside a space: the rest of it is not judged,
                    # so the space is unverified (a broken log already found
                    # still counts as broken).
                    out_of_time = unverified = True
                    break
                try:
                    left = None if budget_s is None else budget_s - (time.monotonic() - started)
                    with _stop_after(left):
                        broken |= not _verify_file(path, root / '.datacore/keys/registry.yaml')
                except _OutOfTime:
                    # The budget ended INSIDE this log (one large log can take
                    # longer than the whole budget): not judged, so unverified.
                    out_of_time = unverified = True
                    break
                except (OSError, ValueError):
                    unverified = True
            if broken:
                result['spaces_broken'] += 1
            if unverified:
                result['spaces_unverified'] += 1
            if not broken and not unverified:
                result['spaces_verified'] += 1
            note((space.path.name, 'broken' if broken else 'could not check' if unverified else 'ok'))
        except (OSError, ValueError):
            result['spaces_unverified'] += 1
            note((space.path.name, 'could not check'))
    if result['spaces_broken']:
        result.update(ok=False, reason='broken')
    elif result['spaces_unverified']:
        result['reason'] = 'time-budget' if out_of_time else 'verification-incomplete'
    elif result['spaces_verified']:
        result.update(ok=True, reason='verified')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True)
    parser.add_argument('--report', action='store_true',
                        help='ledger-only health check: one line per space; exit 0 sound, '
                             '1 broken, 3 could not check (never a pass)')
    args = parser.parse_args()
    if not args.report:
        # The JSON mode is the runtime probe (datacore_status): bounded. --report
        # is the scheduled health check: it checks everything.
        print(json.dumps(check(args.root, budget_s=DEFAULT_BUDGET_S), sort_keys=True))
        return
    # The ledger-only health check (audit C7): integrity of every space's
    # ledger and nothing about the fleet -- the thing to alert on.
    rows = []
    result = check(args.root, per_space=rows)
    for name, verdict in rows:
        print(f'  {name}: {verdict}')
    if result['spaces_broken']:
        print(f"FAIL {result['spaces_broken']} space(s) broken")
        sys.exit(1)
    if result['ok'] is not True:
        print(f"NOT CHECKED {result['spaces_unverified']} space(s) could not be checked "
              f"on this machine ({result['reason']})")
        sys.exit(3)
    print(f"OK {result['spaces_verified']} space(s) verified")


if __name__ == '__main__':
    main()
