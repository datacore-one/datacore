# Recovery runbook

Tasks live in the task ledger (DIP-0034). Start here:

```sh
python3 ~/Data/.datacore/lib/taskledger.py --space ~/Data/<space> check
python3 ~/Data/.datacore/lib/ledger_transport.py status
```

## The check reports a problem

It names the file and the line. Never edit a ledger file. The writer's own machine repairs its
file on the next sync: the published copy wins, and its unpublished events are appended again.

```sh
python3 ~/Data/.datacore/lib/taskledger.py --space ~/Data/<space> cycle
```

A change the sync could not attribute is kept in `<space>/ledger-refused/` for a person to decide.
A wrong task value is corrected with a new `taskledger.py set`, never by removing a line.

## Stranded run branch

**You see:** `git_fleet_sync` or `v2_verify` "no stranded commits" names a
`nightshift/run-*` (or `<writer>-run-<date>`) branch whose commits exist on no
remote, older than a day.

**It means:** a run did its work on a branch that never landed. Its deliverables
and its branch-scoped log (`<writer>-run-<date>.jsonl`, a separate file) are at
risk of being lost with the machine.

**Procedure.** List what is stranded, recover the files the branches added (a
dry run first; it never replays edits to files the default branch has moved on
from, and never deletions), then push.

```bash
git -C ~/Data/<space> branch --no-merged origin/main --list 'nightshift/run-*'
python3 ~/Data/.datacore/lib/nightshift_recover_stranded.py ~/Data
python3 ~/Data/.datacore/lib/nightshift_recover_stranded.py ~/Data --execute
python3 ~/Data/.datacore/lib/ledger_transport.py status
```
