# Recovery runbook

Tasks live in the task ledger (DIP-0034). Start here:

```sh
python3 ~/Data/.datacore/lib/taskledger.py --space ~/Data/<space> check
python3 ~/Data/.datacore/lib/gitsync.py check ~/Data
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
python3 ~/Data/.datacore/modules/nightshift/lib/nightshift_recover_stranded.py ~/Data
python3 ~/Data/.datacore/modules/nightshift/lib/nightshift_recover_stranded.py ~/Data --execute
python3 ~/Data/.datacore/lib/gitsync.py check ~/Data
```

## Stale log (rewound log)

**You see:** `StaleLogError`, `already wrote seq`, or a hash-chain mismatch on a writer's log file.

**Procedure.** Never hand-edit `ledger/*.jsonl`. Fetch the published history, check which lines are valid on `origin/main`, and let `taskledger.py` repair and re-verify the space:

```bash
git -C ~/Data/<space> fetch origin main
python3 ~/Data/.datacore/lib/taskledger.py --space ~/Data/<space> check
git -C ~/Data/<space> status -sb
```

## Edit conflict

**You see:** `gitsync` reports a concurrent edit conflict on a shared file or preserves a refused change under `<space>/ledger-refused/`.

**Procedure.** Inspect the conflicted file or `<space>/ledger-refused/`, resolve the content by hand, stage the resolution, and confirm the repository is clean:

```bash
git -C ~/Data/<space> status
ls -la ~/Data/<space>/ledger-refused/ 2>/dev/null || true
python3 ~/Data/.datacore/lib/gitsync.py check
```

## Forked log

**You see:** Two machines diverged on the same writer's `ledger/<writer>.jsonl` file (a ledger fork).

**Procedure.** Inspect the divergence between local `HEAD` and `origin/main`, restore the published prefix from `origin/main`, and verify the folded state:

```bash
git -C ~/Data/<space> fetch origin main
git -C ~/Data/<space> diff --stat origin/main..HEAD -- ledger/
python3 ~/Data/.datacore/lib/taskledger.py --space ~/Data/<space> check
```

## Bad event on origin

**You see:** A wrong task field or bad record was already pushed to `origin/main`.

**Procedure.** Never rewrite or delete lines in `ledger/*.jsonl`. Append a compensating update with `taskledger.py set` (or cancel the bad task) and re-check:

```bash
python3 ~/Data/.datacore/lib/taskledger.py --space ~/Data/<space> --writer <actor>@<machine> set <task-id> state=CANCELLED
python3 ~/Data/.datacore/lib/taskledger.py --space ~/Data/<space> check
```

## Lost signing key

**You see:** A host's SSH deploy key or API credential was lost or rotated. (DIP-0034 retired per-event ledger signing keys; transport relies on git SSH keys and credentials managed by the broker.)

**Procedure.** Compare credentials across hosts before rotating anything, update the secret store, sync, and verify:

```bash
creds doctor
creds compare <credential-id>
creds sync
```

## Phase-1 rollback

**You see:** A space or host needs to roll back phase-1 automation (`gitsync` or `jobcheck`) to manual operation while investigating a fault.

**Procedure.** Switch the space marker back to `manual` or create the host's `jobcheck-off` stop file, then confirm status:

```bash
printf 'manual\n' > ~/Data/<space>/.datacore/sync-phase
touch ~/.datacore/state/jobcheck-off
python3 ~/Data/.datacore/lib/gitsync.py check ~/Data
```
