# Independent review of v3 reconciliation and production fixes

Reviewed the working-tree changes based on main `7ba586cf`:

- New v3 sections in `Credentials.lean`, `Guards.lean`, and `Knowledge.lean`.
- `tests/test_v3_reconciliation.py` and `tests/mutate_v3_reconciliation.py`.
- Production changes in `taskledger.py`, `taskrun_ops/runner.py`,
  `taskledger_ops/sync.py`, and `policy/policy_engine.py`.
- Relevant existing callers, the new ledger/runner models and replay tests,
  and `findings/v3-reconciliation.md` / `findings/v3-ledger-runner.md`.

This review did not edit production code, models, existing tests, or promise
evals. It independently ran the new regression/replay tests.

## Finding: recurrence fix remains sequential, with a replayed duplicate-successor race

**Medium residual defect; not a new regression introduced by the patch.**

**Owner decision (2026-12-20, board R1):** option A, serialize local completion
and successor admission using the existing ledger lock. Preserve the existing
key checks; cross-host idempotence remains a separate obligation. This does not
introduce another lease system. **Applied:** see `apply-recurrence.md` for the
real-lock regression and serialized model, and `apply-independent-review.md`
for the final correctness and optimization review. The evidence below records
the pre-application defect and the investigation that motivated the decision.

At `taskledger.py:608-618`, the read-before, append, read-after, and successor
creation do not share one transaction. The new comparison checks whether the
task currently has the requested state. It does not establish that this
call's event was accepted or that another call did not already create a
successor.

Deterministic replay against the changed `Ledger` implementation:

1. Owner creates a TODO repeat; worker claims it.
2. Worker appends DONE; the fold rejects the worker confirming its own work.
3. Before the worker's post-append state read, owner closes DONE and creates
   the next occurrence.
4. Worker resumes, sees DONE, and creates a second occurrence.

Observed output from a disposable ledger:

```json
{"closed_state": "DONE", "refused": true, "successors": ["owner@host", "worker@host"]}
```

Reproduction body (run with `.datacore/venv/bin/python`, repository library on
`sys.path`, temporary HOME and cleared agent identity variables):

```python
owner = L.Ledger(scratch, "owner@host")
worker = L.Ledger(scratch, "worker@host")
tid = owner.add("Repeat", state="TODO", scheduled="2026-12-20", repeat="+1d")
worker.claim(tid)
original = worker.append
worker.append = lambda *a, **k: (
    original(*a, **k), owner.set(tid, state="DONE")
)[0]
worker.set(tid, state="DONE")
state, problems = L.state_of(scratch)
assert any("DONE on own work" in p for p in problems)
assert len([t for t in state.values() if t.get("previous") == tid]) == 2
```

The wrapper interposes a second writer at the real append/read boundary; it
does not replace the fold, state read, or successor creation. No real task
files were accessed. The old implementation also admitted this race.

Preserved executable witness:
`tests/test_v3_recurrence_review.py::test_refused_close_observing_another_close_can_duplicate_successor`.
Its isolated run produced **1 passed in 0.12s**; the assertions explicitly
require both successors and the worker's own-work refusal.

The mathematical theorem initially named `refused_close_cannot_repeat` is valid, but its
actual premise is `after.status ≠ requested`. That premise is false in this
interleaving even though this worker's close was refused. Therefore it must
not be summarized as an unconditional guarantee about refused events or
exactly-once recurrence. The existing model comment and findings already
state the sequential limitation; retain it prominently in the final report.

A future repair needs atomic close/successor admission, or accepted-event
identity plus idempotent successor creation. Simply testing current final
state again cannot distinguish the two writers. No broader transactional
redesign was applied in this review.

The coordinator requested the clearer theorem name
`resulting_state_mismatch_cannot_repeat` and a separate Lean counterexample
for this interleaving from the ledger-model owner. That work is tracked in
the ledger findings; this reviewer did not edit the model.

## Other reviewed changes

### Follow-up: relationship to existing leases

Owner asked whether leases already address this finding. The existing runner
acquires a publication lease in `taskrun_ops/runner.py::_claim_and_lease` and
checks it at the result storage boundary through `result_publish.LeaseAuthority`.
Successful runner execution normally sets REVIEW, not DONE. Therefore this
finding must not be presented as two properly leased runners both completing
the task, or as a demonstrated failure of the lease implementation.

The direct `Ledger.set` completion/recurrence path in `taskledger.py:607-620`
does not consult the publication lease or call `commit_fenced`. It reads the
old state, appends under the existing ledger lock, rereads state after releasing
that lock, and creates the successor in a separate locked operation. Claims,
publication leases, and these individual append locks do not make that whole
operation atomic. The ledger fold still correctly refuses the worker's own
DONE; the later recurrence side effect is the gap.

A disposable follow-up replay reused the preserved recurrence witness with
`Ledger.claim` wrapped to acquire a real `LeaseAuthority` lease for the worker.
It used an explicit temporary state file and controlled lease time (`now=1000`,
`ttl=3600`), asserted that a competing owner lease was refused, then ran the
same append/read interleaving. Afterward the worker lease still validated and
the ledger contained two successors. Actual output:

```json
{"active_lease_valid": true, "competing_lease_refused": true, "successors": 2, "worker_close_refused": true, "scope": "direct ledger API; controlled interleaving, not end-to-end runner"}
```

This verifies the direct ledger API gap even with a valid publication lease;
it does not establish a production incident or an end-to-end runner path to
the rejected DONE call. The proposed local remedy should reuse the existing
ledger lock across completion and successor admission, rather than introduce
a second lease system. The existing `commit_fenced` primitive is also available
where an operation actually belongs to the lease holder, but owner confirmation
has different authority from worker publication and must retain that distinction.

No additional concrete regression or proof/code mismatch was found within
the new models' stated boundaries:

- Broker cache binding, TTL boundaries, strict uncached refusal, and the
  cache shortcut match `cred_broker.manager_ops`. The cache witness correctly
  refutes a mandatory fresh probe, not the intentionally cached contract.
- Hook composition matches the actual short-circuit order and its outer
  exception refusal. The model abstracts the individual gate results.
- Context preflight checks every selected output before the write loop.
  Selection, guard classification, filesystem races, and multi-file atomicity
  remain explicit assumptions/exclusions.
- The runner derives approval and the executed/checked task from the same
  event snapshot. The refreshed task also supplies publication metadata;
  the attempt ID is explicitly restored in the executor payload.
- Failed commit-list/path inspections now propagate `None` to refusal. The
  only production caller of each changed helper handles the widened result.
  Failure in verified-commit classification conservatively marks commits
  unverified rather than exempting them.
- Catching `ValueError` alongside `ShellParseError` at shell/host extraction
  maps malformed URL parsing to DENY and does not add an allow branch.

The reconciliation mutation mapping covers all 12 currently added explicit
theorems. Each mutation changes a definition and requires an error within
the target theorem's span; the reviewer found no mutation relying solely on
an unrelated or parse failure.

## Independently executed checks

```text
.datacore/venv/bin/python -m pytest -q \
  .datacore/specs/datacore-lean/tests/test_v3_reconciliation.py \
  .datacore/specs/datacore-lean/tests/test_v3_ledger_runner_replays.py \
  .datacore/specs/datacore-lean/tests/test_v3_policy_algos_replay.py --tb=short
541 passed in 3.45s
```

One initial invocation used the nonexistent plural name
`test_v3_policy_algos_replays.py`; pytest collected nothing and exited 4.
The corrected invocation above passed. `git diff --check` on the four
production files exited 0. No full-library build was run by this reviewer.

The sync model's final mutation run was also repeated and saved to
`findings/v3-gitsync-mutations.json`: clean baseline, **18 explicit theorems,
18 semantic mutants killed at the named proof**.
