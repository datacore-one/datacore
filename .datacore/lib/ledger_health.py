#!/usr/bin/env python3
"""Read-only, content-free ledger verification for installed runtime clients.

Every space on the task ledger (DIP-0034; its marker says `taskledger`) is judged by the task ledger's one check
(taskledger.check: the writer files and the log beside them). A space not on the task ledger has no ledger here and
is not counted. The old ledger's verifier went with it on 6 December 2026.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import taskledger  # noqa: E402
from spaces import discover_spaces  # noqa: E402


#: Seconds the check may spend before it stops starting new spaces. The MCP
#: server's datacore_status runs this inside a 30 s call limit (promise MOD-7);
#: with no verified-prefix markers (a fresh install, a cleared state folder) a
#: full verify took over two minutes and the tool answered nothing at all.
DEFAULT_BUDGET_S = float(os.environ.get("DATACORE_LEDGER_HEALTH_BUDGET_S") or 20)


def check(root, per_space=None, budget_s=None):
    """Content-free verdict over every task-ledger space.

    `per_space` (a list) receives one (space name, ok | broken | could not check)
    per space with a ledger -- for the `--report` mode, never in the JSON.

    `budget_s` bounds the work: once spent, every space not yet started is
    unverified (reason `time-budget`), never verified. None checks everything.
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
        if not taskledger.switched(space.path):  # no task ledger in this space: nothing to judge here
            continue
        try:
            problems = taskledger.check(space.path)
            week = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)).isoformat()
            warned = [e["data"].get("text", "") for e in taskledger.log_entries(space.path)
                      if e["type"] == "warning" and str(e.get("at", "")) >= week]  # a warning stops nothing
        except (OSError, ValueError):
            result['spaces_unverified'] += 1
            note((space.path.name, 'could not check'))
            continue
        result['spaces_broken' if problems else 'spaces_verified'] += 1
        note((space.path.name, 'broken' if problems else 'ok' if not warned else
              f"ok; {len(warned)} warning{'s' if len(warned) > 1 else ''} this week: {warned[-1]}"))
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
