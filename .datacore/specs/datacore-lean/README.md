# datacore-lean — machine-checked models of Datacore core

## Current v3 audit

Target implementation: main `7ba586cf727a8a05adc8351b7b67fbdf48eb61ac`.
The release tag `v3.0.0` points to the earlier `552eb3da` commit. The audit
also includes the focused source corrections documented in the v3 findings.

The unchanged baseline built and audited 2,580 theorem constants with no
detected gaps or disallowed axioms. This count includes generated constants
and historical proofs; it is **not a count of v3 guarantees**.

| Model | Current scope |
|---|---|
| `Credentials` | `cred_broker/` verifier, cache/serve branch, resolution and parser contracts; uncached get/doctor agreement |
| `Guards` | restricted-host abstraction, effective effect permissions, readable injection-gate path, three-stage hook composition |
| `Knowledge` | `context/` layer restrictions and all-selected-output preflight; historical sections archived separately |
| `V3Policy` | ABAC precedence and matching, loader rejection, shell token/target abstraction and restricted dynamic-target refusal |
| `V3Algorithms` | HLC, lease fencing, nonce registry, capability acceptance, circuit breaker and DAG ordering |
| `V3Ledger` | task fold transitions, recurrence, event rewrapping and sync refusal |
| `V3Runner` | approvals, snapshot consistency, settlement and publication fencing |
| `V3GitSync` | sync FSM, scalar and one-sided semantic merge, inbox-ID and old-inode interleavings |

Read `findings/v3-*.md` and `survey/v3-*.md` for exact guarantees,
counterexamples, assumptions, replay commands and mutation results. In
particular, Python-to-Lean refinement is tested on fixtures, not proved by
translation. Classifiers, clocks, filesystems, external checks and
cryptographic primitives remain explicit trust boundaries.

```
lake build
python3 formal_check.py --project . --base 7ba586cf
```

From the Data root, replay tests are under
`.datacore/specs/datacore-lean/tests/` and use `.datacore/venv/bin/python`.
Mutation scripts there compile modified **temporary copies**, requiring a
clean baseline and a failure in each named theorem. Their evidence is saved
in `findings/`. All five owner decisions are applied locally; the previously
pending policy regressions now run in normal pytest collection. Application
evidence and the final correctness/optimization review are in `findings/apply-*.md`.

Final checks: 989 combined tests pass; 116 newly authored audit theorems have
killed semantic mutations. The active gate audits 1,063 theorem constants with
no gaps or disallowed axioms. The historical project separately audits 2,580.
The repository-wide pytest invocation still stops at 114 collection errors;
this is not a claim that the full suite passes.

`verify.yaml` now maps refactored implementation packages as well as facades.
Its source map is a drift dependency list, not whole-file verification.
The vendored checker matches the dev module. The local pre-push hook finds
it once tracked; no hook configuration was changed. Historical drift warnings
against older commits persist until the local reconciliation is committed,
because the checker compares committed `base...HEAD` changes.

## Separate historical build

The owner selected archive with a separate historical build. The exact
pre-audit proof tree at main 7ba586cf is preserved in [historical/v2](historical/v2/ARCHIVE.md),
including its toolchain, build configuration, models, decisions, surveys and
findings. A source manifest records all 62 original files byte-for-byte.

The active build imports only DatacoreSpec. The six empty-coverage models,
the old six-file LedgerSpec library, LedgerPolicy, LedgerSeal and the old
Phase-1 Projector are outside the active gate. Projector's surviving facade
now uses the new task ledger, not the implementation its old model describes.
Mixed models retain relevant core sections; old ledger glue and sections
belonging to extracted modules build in the historical project.

The protected Phase-4 projector eval explicitly builds its old model.
DatacoreSpec/Projector.lean is a compatibility link to the archived source;
it is absent from the active root imports and coverage map. Its explicit
historical check remains available without adding to active theorem counts.

Run the historical build explicitly from historical/v2:

```sh
lake build
lake env lean AuditAll.lean
```

Historical counts are reported separately and never added to active v3
assurance. Historical Python replay references are retained for provenance;
these commands rebuild Lean proofs, not deleted Python implementations.
The checker remains unchanged. No new dependency or build framework was added.
