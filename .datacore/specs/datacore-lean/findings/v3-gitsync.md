# v3 sync formal verification findings

Target: main `7ba586cf727a8a05adc8351b7b67fbdf48eb61ac`.
The initial audit did not edit production code or existing tests. The owner-approved
caller contract below now changes `gitsync_ops/merge.py` and adds integration coverage.
The model now contains **21 explicit theorems**, each with a killed semantic
mutation. Generated Lean theorem constants are not counted as authored theorems.

## Confirmed: late append can be lost when the saved old inode is removed

**Verdict: CONFIRMED + OWNER CHOSE NO CHANGE. High potential impact; frequency unmeasured.**

**Owner decision (2026-12-20, board S2):** leave the current sync behavior
unchanged and keep this finding for future reference. No writer coordination,
aside retention, or quiescence enforcement is authorized by this decision.
The controlled reproduction below remains available; no production occurrence
was found in the incomplete historical search. This decision does not establish
an unconditional no-loss guarantee. Revisit if an actual lost-write incident
matches this mechanism or real writer behavior demonstrates relevant overlap.

`gitsync_ops/merge.py:449-469` promises to preserve every writer edit after the
old commit. It links the old inode into a temporary aside directory, reads it
twice, and removes that directory when the final read reports no remaining edit.
The final read and removal are separate operations. A writer with an already
open descriptor can append between them. The last line is then absent from the
live file, Git history, and retained aside; `adopt` returns an empty notes list.

The replay creates a disposable repository with `old\n`, constructs a new commit
containing `remote\n` without replacing the live inode, and opens an append writer.
It runs the **actual `gitsync.adopt`** implementation. At entry to its actual
aside-directory removal, the writer appends `late-writer-line\n`, then the real
removal proceeds. Assertions confirm: no notes, live file only `remote\n`, no
remaining aside directory, and the late line absent from the new commit. This
is a deterministic permitted interleaving, not a timing-dependent stress test.

- Replay: `tests/test_v3_gitsync_replay.py::test_append_after_final_carry_over_counterexample`.
- Lean counterexample: `late_writer_after_final_scan_counterexample`.
- Positive control: `writer_before_final_scan_is_preserved`.
- Mitigation considered, not selected: require participating writers and sync to use a shared
  append/lock protocol; keep recoverable old inodes until a defined retirement
  condition is satisfied during migration. Retention alone mitigates loss but
  does not prove that the live file contains every late append.
- Alternative: explicitly limit the contract to writers quiescent before the
  final scan, enforce that precondition, and report uncoordinated writers.
- A longer sleep is not a proof of quiescence. No live data or deployment was
  changed; the replay only removes its own disposable fixture files.

## Confirmed: duplicate inbox IDs can resurrect remotely processed work

**Verdict: CONFIRMED + OWNER CONTRACT APPLIED. Conditional on malformed duplicate-ID input.**

**Decision S1 applied:** keep the low-level `inbox_merge` algorithm unchanged and
require callers to validate unique local parsed IDs. Both production callers
now check the IDs returned by the same `org_union_merge.split` parser used by
the merge. The other existing duplicate-ID helper only recognizes property
drawers, so it cannot validate this parser's broader accepted syntax.

For conflicting commits, invalid local IDs use the existing keep-local/review
path: the note names duplicate inbox IDs and points to remote Git history.
For a file changed by a writer during adoption, invalid local IDs use the
existing general merge fallback. Neither fallback claims the specialized
inbox rule's no-resurrection guarantee. No new parser, state file, or framework
was introduced. The old-inode carry/cleanup code is unchanged by owner choice.

New caller-dispatch theorems: `duplicate_ids_skip_special_merge`,
`unique_ids_use_special_merge`, `checked_merge_keeps_new_capture`. They model
dispatch after parsing, not the general-merge fallback or parser correctness.
See `apply-inbox-contract.md` and `apply-inbox-mutations.json` for applied
decision checks. The low-level counterexample remains executable evidence of
what happens when a caller violates the documented precondition.

`gitsync_ops/merge.py:234-249` says an entry removed on the other side never
returns. Its exclusion logic compares old **blocks**, then published **IDs**.
For base entry `task-a`, if ours retains its original block and adds a differently
worded block with the same ID while theirs removes the entry, the second block
is appended. The entry with `task-a` is present again.

- Replay: `test_duplicate_id_resurrection_counterexample_is_current_behavior`.
- Lean: `duplicate_id_resurrection_counterexample`.
- This test records the current defect; it is not an endorsed regression
  requirement for future implementations.
- The existing duplicate-ID inbox test in `test_gitsync.py:1009-1015` checks that
  a different base ID does not return. It does not check the duplicated ID.
- Semantic non-inbox Org merge detects duplicate IDs and keeps the local copy
  for review (`_settle_org`); this protection does not apply to `inbox_merge`.
- Original proposed alternatives: reject duplicate inbox IDs at the low-level
  merge, or document and enforce the unique-ID caller contract. The owner
  selected the caller contract; implementation details are recorded above.
- Positive theorem: `unique_ids_prevent_resurrection` proves no base ID enters
  the appended list when every base block remains locally and local IDs are
  unique. It does not assume the desired conclusion.

## Properties that hold under the stated model boundary

**Verdict: REFUTED (suspected failure not present; stated property proved).**

| Property | Theorems | Live-code evidence |
|---|---|---|
| Conflict has priority; equal trees do not suppress unpushed history; six FSM actions reachable | `conflict_has_priority`, `same_tree_does_not_hide_unpushed_history`, `six_actions_reachable` | All 32 combinations of ahead/behind/dirty/conflict and equal/different tree OID |
| Normal sync hold/loss refuses before push; successful attempted push has successful result; push is reachable | `normal_hold_never_publishes`, `normal_loss_blocks`, `normal_successful_push_requires_push_ok`, `normal_publish_reachable` | 256 actual `_sync_space_attempt` branches with Git/effect inputs stubbed; distinguishes synced-after-adoption from an attempted push |
| Scalar conflict iff both sides differ from base and each other; unilateral edit retained | `scalar_conflict_exactly`, `scalar_unilateral_preserved` | 64 actual `_merge_scalar` combinations |
| Delete/modify retains changed survivor with conflict; deleting unchanged node takes effect | `delete_modify_preserves_and_reports`, `delete_unchanged_stays_deleted` | 16 actual `_merge_one_sided` combinations |
| Exact old block not reintroduced; already-published ID not duplicated; unique IDs prevent resurrection | `exact_base_block_is_not_reintroduced`, `published_id_is_not_duplicated`, `unique_ids_prevent_resurrection` | Actual `inbox_merge` fixture with one remote-processed entry, one preserved entry, and one new local entry |
| Another writer's staged OID is preserved | `independent_staging_preserved` | Actual `_compute_index_entries` against a stubbed index snapshot |

**Verdict: DOWNGRADED (not an unconditional promise).** A blocked normal space
sync may publish eligible whole-line ledger growth via `push_ledger`. That is
explicitly implemented as a separate fallback. The new normal-path theorems
do not cover it. Also, a sync can correctly report `synced` after adopting
remote commits without any push; the theorem concerns **successful attempted
pushes**, not every `synced` return.

## Verification commands and observed output

The following are initial-audit results (18 theorems). Current applied-decision
checks and the 21-theorem mutation result are in `apply-inbox-contract.md`.

From `~/Data`:

```text
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_gitsync_replay.py
9 passed in 0.21s

.datacore/venv/bin/python -m pytest -q .datacore/lib/tests/test_gitsync.py .datacore/lib/tests/test_algos.py -k 'gitsync or sync_fsm or org_tree'
102 passed, 8 deselected in 17.53s

python3 .datacore/specs/datacore-lean/tests/v3_gitsync_mutations.py
baseline: pass; explicit theorems: 18; killed semantic mutants: 18
```

The mutation runner compiles the baseline, mutates one source definition in a
scratch Lean copy, and requires a proof error within the named theorem's source
span. Parse errors and unrelated failures do not count. It requires the mutation
mapping to equal the complete set of explicit theorem names. Mutations restore
unsafe branch behavior, drop conflict reporting, remove inbox exclusion checks,
overwrite independent staged data, retain the aside (refuting the loss trace),
or remove the carry operation (refuting the positive trace).

Existing Git integration tests and the late-writer replay ran outside the file
sandbox solely to restore normal temporary-directory identity; all Git remotes
were local fixtures, network effects in new branch tests were stubbed, and no
real service was contacted. The initial seven pure replay tests also passed inside the sandbox.

## Limits

### Frequency and production-incident clarification

The audit did **not** measure an occurrence rate. Its late-writer test deliberately
places an append after the final scan; deterministic reproduction proves the
interleaving is possible, not that it is frequent in normal operation.

A follow-up search of PLUR memory, Datacore knowledge/journals, and Datacore
development journals/reports found no recorded production incident attributed
to this exact old-inode retirement race. The knowledge search reported
incomplete coverage. This is not evidence that the race has never occurred;
other historical inbox/sync problems must not be counted as this mechanism.

The current implementation waits 0.1 seconds after replacement/index updates
before its final carry-over scan. A vulnerable writer must retain its old open
file across replacement and append after that final scan. Only files actually
replaced during adoption are exposed to this mechanism. Short open/write/close
operations reduce the opportunity; long-held descriptors, buffering or a paused
writer increase it. No timing distribution or workload exposure was measured.
The canonical Org transaction code uses atomic output replacement, so its write
path is not the held-open append pattern of the counterexample; this does not
establish that every writer uses that path or prove freedom from other races.

The high-impact classification describes the consequence of a lost write, not
high measured likelihood. A broad writer-protocol redesign cannot be justified
by a claimed incident frequency from this audit. Actual writer behavior and
replacement frequency would need measurement to estimate operational risk.

This is not a proof of the complete Git implementation, all failure returns,
shell transport, whole-line ledger fallback, filesystem durability, arbitrary
concurrency, or the complete Org parser/diff/forest/render pipeline. The selected
scalar and node primitives have mathematical proofs; the higher-level existing
integration tests are empirical evidence. OID equality is opaque. Full-library
build and axiom audit belong to the coordinating audit.

Files added: `DatacoreSpec/V3GitSync.lean`, `survey/v3-gitsync.md`, this findings
file, `tests/test_v3_gitsync_replay.py`, `tests/v3_gitsync_mutations.py`.
