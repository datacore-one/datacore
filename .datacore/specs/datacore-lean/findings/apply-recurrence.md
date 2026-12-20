# Apply local recurrence serialization

**Decision R1: APPLIED.** The owner selected option A after confirming that
publication leases protect a different operation. `Ledger.set` now holds the
existing shared local ledger lock from the old-state read through successor
admission. It calls the existing unlocked append method and a small shared
`_add_unlocked` creation helper; no nested lock or second lease is introduced.

## Files and tests

- `taskledger.py`: move the existing creation/key check into `_add_unlocked`,
  called by ordinary `add` and recurrence; serialize `set` with the existing lock.
- `tests/test_v3_recurrence_review.py`: replace the deliberately unsafe witness
  with `test_refused_close_cannot_observe_another_close_and_duplicate_successor`.
  Two actual threads use real file locks; the owner closes immediately after
  the worker's first lock release. This is the original permissible interleaving,
  now after the whole worker operation rather than only its append. Explicit
  timeouts report deadlock. Add controls for key validation, next date, series,
  clearing run metadata, repeated close, and cancelled-key refusal.
- `DatacoreSpec/V3Ledger.lean`: retain the old interleaving as historical evidence;
  add a serial operation and two new theorems. The general bound covers any
  finite list of DONE callers. A positive witness covers refused worker,
  accepted owner and repeated owner completion.
- `tests/v3_ledger_runner_mutations.py`: add mutations for both new theorems;
  the stale-state mutation reopens the possibility of duplicate admission.
- `findings/v3-ledger-runner.md`: update current verdict and evidence.

No promise evals, runner model, real task data, network services or shared
manifest/root imports were changed by this slice.

## Observed verification

Before production edit:

```text
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_recurrence_review.py
1 failed, 2 passed in 0.27s
assert len(successors) == 1: actual 2
```

After production edit:

```text
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_recurrence_review.py .datacore/specs/datacore-lean/tests/test_v3_ledger_runner_replays.py
14 passed in 0.61s

.datacore/venv/bin/python -m pytest -q .datacore/lib/tests/test_taskledger.py .datacore/lib/tests/test_taskrun.py .datacore/lib/tests/test_dip0034_vnext_fields.py .datacore/specs/datacore-lean/tests/test_v3_recurrence_review.py .datacore/specs/datacore-lean/tests/test_v3_ledger_runner_replays.py
116 passed in 25.21s

lake env lean DatacoreSpec/V3Ledger.lean
exit 0; no warnings

python3 .datacore/specs/datacore-lean/tests/v3_ledger_runner_mutations.py
40/40 killed at their named theorem (22 ledger, 18 runner)
```

The broader targeted test command used normal filesystem identity outside
the filesystem sandbox and the repository's existing disposable-state fixtures.
The initial and focused regressions ran inside the sandbox. Mutation evidence
is machine-readable in `findings/v3-ledger-runner-mutations.json`.

## Code-quality review and limits

The implementation reuses `_locked`, `_prepare_write`, `_append_unlocked` and
the original key check. Extracting `_add_unlocked` avoids duplicating that
check or making the lock reentrant. No new dependency, cache, storage file,
schema, lease abstraction or alternate recurrence path was added. Existing
caller/test searches found no callers overriding `Ledger.append` for `set`.
The source change is net nine lines versus main, including the earlier
three-line resulting-state guard; this application adds net six lines.

The lock serializes participating local calls; it does not coordinate separate
host clones. Two durable events are still written separately, so a crash or
key-validation failure can leave a closed task without its successor; this
pre-existing behavior is not promoted to crash-atomicity. The generic proof
excludes intervening edits/reopens and assumes scheduled recurrence and no
key-admission failure. Key refusal only suppresses successor creation.

No additional optimization justified a separate abstraction. The parent must
independently review this code, rerun integration checks, and report the complete
repository suite separately.
