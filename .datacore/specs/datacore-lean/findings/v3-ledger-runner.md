# V3 ledger, runner and publication verification

Baseline: main `7ba586cf727a8a05adc8351b7b67fbdf48eb61ac`. Evidence is from this checkout and disposable fixtures, without network, real tasks or credentials. Production edits were restricted to three coordinator-approved source files.

## Confirmed and fixed

### Refused self-completion created a new repeat — sequential defect fixed

`taskledger.Ledger.set` appended a worker's `state=DONE`, which `_fold_set` correctly refused, then independently generated the next occurrence. Replay: a TODO repeat claimed by `worker@host` remained TODO and reported “DONE on own work”; nevertheless one successor appeared, scheduled one day later.

The regression `test_refused_close_must_not_create_repeat` failed before the fix with `assert 1 == 0`. The fix checks the resulting folded state before creating a successor. `test_accepted_close_creates_one_repeat_and_repeated_close_none` also verifies the legitimate and sequential repeated-close paths.

Historical theorem: `V3Ledger.refused_done_still_repeats`. Fixed theorems: `resulting_state_mismatch_cannot_repeat`, `accepted_close_repeats`, `repeated_close_no_duplicate`. The first requires that the resulting state differ from the requested state: it does not prove that every refused event is independently recognized. These are sequential guards.

### Concurrent recurrence admitted two successors — local serialization applied

Independent review replayed a remaining race against the patched Python: the worker reads TODO and appends its own DONE, which is refused. After that append unlocks but before the worker's post-state read, the owner closes the task and creates its successor. The worker now sees DONE and creates another successor. Observed result: final state DONE, self-work refusal recorded, and successors from both `owner@host` and `worker@host`.

The historical interleaving counterexample `V3Ledger.interleaved_refusal_can_duplicate_successor` models the worker's refused close, the owner's accepted close and successor, and the worker's delayed successor check. Its semantic mutation adds a successor-deduplication condition and must break the two-successor witness. The original observation is retained in `findings/v3-independent-review.md`; `tests/test_v3_recurrence_review.py` now checks the owner-selected safe behavior at the same real lock-release boundary.

**Decision R1 applied:** reuse the existing ledger lock around the entire local
`Ledger.set` read/close/read/successor operation. `add` and recurrence share
`_add_unlocked`, preserving the existing key check without nested lock acquisition.
There is no new lease, registry, persistent field or policy. Publication leases
still guard their existing result-publication boundary.

Test-first evidence: the revised deterministic real-lock replay failed before
the change with two successors (`1 failed, 2 passed`), then passed with one
owner-created successor and the worker's self-completion refusal still recorded.
Controls preserve repeated-close behavior, successor keys and run-field clearing,
and the existing refusal for a cancelled keyed occurrence.

`serialized_closes_at_most_one` proves the bound for any finite list of local
DONE callers whose complete operations serialize; `serialized_refusal_then_owner_creates_one`
shows the refused worker followed by legitimate owner completion and another
completion creates exactly one successor. Both semantic mutations reintroduce a
stale task snapshot and fail at the named theorem. The two event appends are
separately durable, not a crash-atomic transaction. Cross-host idempotence,
intervening reopen/edit operations and crash recovery remain outside this guarantee.
Application evidence and code-quality review: `findings/apply-recurrence.md`.

### Runner checked a stale task contract

`runner.one` refreshed state for execution but passed its originally selected task to `_finish_task`. Replay: `before_claim` changed the owner's check from `true` to `false`; the executor received `false`, acceptance ran `true`, and the task entered REVIEW. The intended regression failed with `checked: true` versus expected `checked: false`.

The fix loads one post-claim event snapshot, derives both approval and task fields from it, and passes that task through execution and finishing. The executor receives the recorded attempt explicitly. This also binds result destination and output metadata to the same snapshot. The test verifies the task now fails acceptance and does not enter REVIEW.

A separate snapshot test updates check/title/destination before claim, then changes them again in the guard after approval. Execution, acceptance and publication consistently use the approved snapshot; only `fresh.md` is written. Later edits remain in the ledger but do not silently change the already chosen execution contract.

Historical theorem: `V3Runner.stale_check_can_review`. Fixed theorems: `snapshot_check_used`, `failed_snapshot_cannot_review`. This does not claim that later concurrent ledger edits are prevented; it guarantees the chosen execution contract stays consistent within this path.

### Failed Git inspection permitted sync

`taskledger_ops.sync._unverified_commits` and `_commit_touched_files` collapsed failed `_out` results (`None`) into empty lists. With an unpushed `code.py`, failure of `git rev-list` or `git diff-tree` made `safe_to_sync` return `''`, which authorizes sync. Both branches were replayed against the real Python with the Git-output boundary stubbed to fail; no Git push or network command ran.

Two parametrized regressions failed before the fix. The helpers now propagate `None`, and `safe_to_sync` returns `cannot tell what is unpushed: commit or changed-path inspection failed`.

Historical theorem: `V3Ledger.unknown_inspection_allowed_historically`. Fixed theorems: `unknown_inspection_refuses`, `clean_inspection_reachable`, `nonempty_inspection_refuses`.

## Claims verified within stated model boundaries

| Candidate verdict | Theorems / replay |
|---|---|
| REFUTED: closed edit/claim and foreign release bypass | `closed_blocks_set`, `closed_claim_unchanged`, `foreign_release_unchanged`; live fold replay |
| REFUTED: another host bypasses independent review | `self_done_refused`, `actor_not_host_controls_review`; worker actor vs machine replay |
| REFUTED: release erases worker identity | `release_keeps_worker`; actual fold test |
| REFUTED: occupied claims can be stolen | `occupied_claim_unchanged`; claim/release replay |
| REFUTED: creator or old stamp independently reapproves changed work | `creator_cannot_self_approve`, `standing_stamp_not_fresh`, `edit_invalidates_old_approval`; actual `_approved` replay |
| REFUTED: arbitrary repeat inherits approval | `repeat_needs_source`, `repeat_needs_trusted_creator`; actual `_approved` replay |
| REFUTED: planned, escaped or fenced settlement enters REVIEW | `plans_cannot_review`, `escaped_cannot_review`, `fenced_cannot_review`; existing runner/publication suites |
| REFUTED: stale/expired/foreign publication replaces destination | `stale_token_preserves_bytes`, `expired_preserves_bytes`, `wrong_holder_preserves_bytes`; actual LeaseAuthority calls preserve old bytes |
| REFUTED: success-only external adapter is enough | `external_success_requires_callback`; live adapter returns True without callback and publication refuses |
| REFUTED: rewrap changes canonical command | `rewrap_preserves_command`; actual `reappend` and `command_payload` equality |

Positive witnesses cover open claim, independent close, explicit reopen, fresh person reapproval, review settlement, valid publication, legitimate recurrence and clean sync inspection.

## Verification commands and observations

- After applying decision R1: `lake env lean DatacoreSpec/V3Ledger.lean` exits 0
  without warnings; the mutation runner kills **40/40** mutations (22 ledger,
  18 runner). Targeted ledger/runner/vNext and formal replay command in
  `findings/apply-recurrence.md`: **116 passed in 25.21s**. Earlier counts below
  describe the pre-decision audit.

- `lake env lean DatacoreSpec/V3Ledger.lean` and `lake env lean DatacoreSpec/V3Runner.lean`: both exit 0.
- Initial `python3 .datacore/specs/datacore-lean/tests/v3_ledger_runner_mutations.py`: **37/37 semantic mutations killed at their named theorem**. Independent review then added the concurrent recurrence counterexample and its mutation; the expanded run is recorded below. Every explicit theorem has one mutation; the script asserts exact set equality. It rejects failures that only occur elsewhere. Machine-readable evidence: `findings/v3-ledger-runner-mutations.json`.
- Expanded mutation run after the concurrency review: **38/38 killed**, including `interleaved_refusal_can_duplicate_successor`. `lake env lean DatacoreSpec/V3Ledger.lean` exits 0. Independent replay rerun: `.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_recurrence_review.py --tb=short` — **1 passed in 0.12s**, confirming the current two-successor behavior rather than endorsing it.
- Initial live behavior witnesses: 6 passed. After changing the two observed defects to intended safety assertions, **2 failed, 4 passed**, before production edits. The sync failure-injection pair separately produced **2 failed, 7 deselected**, before its fix.
- Final targeted command: `.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_ledger_runner_replays.py .datacore/lib/tests/test_taskledger.py .datacore/lib/tests/test_taskrun.py .datacore/lib/tests/test_result_publish.py .datacore/lib/tests/test_taskledger_cli.py .datacore/lib/tests/test_taskrun_runners.py --tb=short` — **154 passed in 30.74s**.
- After adding the explicit shared-snapshot test (no further production changes), the focused replay file passed **11 tests in 0.68s**. The expanded command now collects one more test; its updated total is left to the coordinator's independent rerun.
- The first sandboxed surrounding-suite run failed on read-only home lock files. It was rerun outside that filesystem sandbox with existing test isolation, without weakening guards, and passed. System `python3` lacks pytest; the repository's existing `.datacore/venv/bin/python` was used.
- `git diff --check` on the three production files: exit 0.

## Scope and limitations

Models are control-flow projections, not verified compilation of Python. The ledger model projects canonical states and relevant fields; chronological sorting, JSON validation, arbitrary fields, hashes, filesystem durability and multi-host convergence are not proved. Approval models token freshness and trusted classification predicates; it does not prove complete repeat-chain traversal, canary matching, repair classification, roster correctness or token authenticity. Existing tests explicitly permit a different agent to relay a human approval token; that is intended behavior, not a finding.

Publication assumes finite time comparisons, filesystem lock/atomic-replace semantics, and a conforming external `commit_fenced` adapter. An external implementation that invokes the callback and then lies or raises cannot have its filesystem effects rolled back by this wrapper. The model proves the reporting gate, not correctness of an arbitrary backend. The models do not establish atomic distributed recurrence, global claim uniqueness across unsynchronized clones, or full safety of shell checks.

The coordinator must independently rerun the targeted command, build the complete project, include these models in imports/coverage, and report the full repository suite separately. The owner-selected local recurrence decision was applied; no remote action, commit, push or promise-eval edit was performed by this cluster.
