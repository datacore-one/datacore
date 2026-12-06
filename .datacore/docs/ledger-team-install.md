# The ledger for a team

A space runs on the task ledger (DIP-0034) when `.datacore/ledger-phase` in it says `taskledger`.
There is no server, key or registry to set up: each person's machine appends to its own file in
`ledger/`, and git carries the files.

1. In a new space (no tasks in `org/next_actions.org` yet): `echo taskledger > .datacore/ledger-phase`, commit, push.
2. On each machine, declare who writes: `DATACORE_ACTOR=<name>` in `~/.datacore/identity.env`.
3. Add a task: `python3 .datacore/lib/taskledger.py --space <space> --writer <name>@<machine> add "Title"`.
4. Publish and receive: `python3 .datacore/lib/taskledger.py --space <space> --writer <name>@<machine> cycle`.
5. Check: `python3 .datacore/lib/taskledger.py --space <space> check` prints `ok`.

The guide for the old signed event ledger was removed with it on 6 December 2026; it is in git history.
