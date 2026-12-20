# Applied inbox caller contract

## Decision results

- **Unique-ID caller contract (S1): APPLIED.** The low-level `inbox_merge`
  algorithm is unchanged. Both production callers validate unique local
  named-entry IDs using the same existing Org splitter. Invalid conflict input
  follows the existing keep-local/review path, with the duplicate-ID reason
  and remote history reference preserved. Invalid live-write input follows
  the existing general merge fallback. The specialized no-resurrection
  guarantee does not cover either malformed-input fallback.
- **Late old-inode write (S2): APPLIED AS NO CHANGE.** No carry-over, swap,
  retirement, or sleep behavior was changed. The deterministic counterexample
  and the owner's decision remain in `v3-gitsync.md`.

## Test-first evidence

Before production changes:

```text
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_inbox_contract.py
4 failed, 2 passed in 0.13s
```

Each failure showed an actual production caller invoking `inbox_merge` with
duplicate local IDs. The two valid-input controls passed. Cases cover IDs both
inside and outside property drawers, because `org_union_merge.split` accepts
both while the pre-existing semantic-Org duplicate checker recognizes only
property drawers.

After the implementation and reporting refinement:

```text
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_inbox_contract.py .datacore/specs/datacore-lean/tests/test_v3_gitsync_replay.py .datacore/lib/tests/test_gitsync.py .datacore/lib/tests/test_algos.py -k 'inbox or gitsync or sync_fsm or org_tree'
118 passed, 8 deselected in 23.76s
```

All Git remotes in this run were disposable local fixture repositories.
The run used normal filesystem identity outside the sandbox because the
sandbox's temporary-directory ownership changes break the existing fixture
assumptions. No real task, remote service, credential, or repository was changed.

Added tests:

- `test_v3_inbox_contract.py`: four duplicate-ID caller checks and two valid
  controls, preserving processed-entry exclusion and anonymous/new captures.
- `test_gitsync.py::test_inbox_contract_invalid_ids_keep_local_copy_and_report_remote_history`:
  full sync of disposable repositories preserves the local duplicate input,
  emits one review record with the duplicate-ID reason, and retains the
  published input at the named Git history reference.

No pre-existing test assertion was weakened or deleted. The low-level
duplicate counterexample and late-writer counterexample still pass unchanged.

## Formal checks

```text
cd .datacore/specs/datacore-lean && lake env lean DatacoreSpec/V3GitSync.lean
exit 0

python3 .datacore/specs/datacore-lean/tests/v3_gitsync_mutations.py
baseline: pass; explicit theorems: 21; killed semantic mutants: 21
```

Evidence: `apply-inbox-mutations.json`. Three new theorems cover caller dispatch:
duplicates skip the specialized rule, unique IDs reach it, and a valid new
capture survives. They use the actual list uniqueness condition rather than
assuming a successful validator. Python parser correspondence remains tested,
not formally translated. Fallback merging and arbitrary writer interleavings
remain outside these three properties.

## Files and code-quality review

Production change: `gitsync_ops/merge.py`. The existing parser, duplicate
checking pattern, conflict review path, and general live-merge fallback are
reused. One six-line helper is shared by the two callers; it deliberately does
not replace the unrelated semantic-Org helper with a different parser. No new
configuration, dependency, persistent state, or general-purpose wrapper was added.

Self-review found that existing conflict-note formatting would discard the
duplicate-ID reason. It now preserves an existing reason suffix while retaining
the history reference; the integration test checks the delivered note. The
low-level merge body and old-inode transfer logic are unchanged.

Other changed/added files: `DatacoreSpec/V3GitSync.lean`,
`tests/v3_gitsync_mutations.py`, `tests/test_v3_inbox_contract.py`, the new test in
`.datacore/lib/tests/test_gitsync.py`, `findings/v3-gitsync.md`, this report and
the mutation evidence. No runtime optimization was warranted beyond sharing
the small validator; speculative caching would add state and complexity.

The coordinator still owns the combined build, full-suite result, source
fingerprints, and final independent code review.
