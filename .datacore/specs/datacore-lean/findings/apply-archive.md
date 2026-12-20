# Historical proof retirement — owner decision applied

The owner selected a separate historical build. `historical/v2` preserves all
62 tracked files of the original proof tree at main
`7ba586cf727a8a05adc8351b7b67fbdf48eb61ac` byte-for-byte, including the toolchain,
Lake configuration, models, audit commands, findings and decisions. Its
`source-manifest.json` records every file digest and the source revision.

The default build now has only the DatacoreSpec target. All six empty-coverage
models, the six-file LedgerSpec library, LedgerPolicy and LedgerSeal have
left the active build. Projector also moved: inspection found its model names
the deleted Phase-1 ledger/projector.py and projection_state.py, while the
surviving ledger_project_org.py facade now delegates to the new task ledger.
Keeping that facade in the drift map did not make the old proof current.

One explicit-build compatibility link remains: DatacoreSpec/Projector.lean
points to the archived source, because the protected Phase-4 projector promise
eval explicitly invokes that module. Removing its path made that eval fail at
setup. The link preserves the unchanged eval's historical check without
duplicating the source or importing it into the active library root. It has no
active coverage entry and contributes nothing to the active axiom count.
The checker still scans its source for gaps because it traverses the model
directory; this does not build/import that module into the default target.
The structural test verifies the exact link destination. No promise eval was
edited, weakened, skipped or deleted. This compatibility result is historical,
not evidence that the old projector model describes the new task ledger.

Mixed models retain relevant core sections:

- Guards: host, effect and injection gates, pre-push, commit partition, v3 hook composition.
- Knowledge: context-layer guards and v3 all-output preflight.
- GitFleet: actor identity resolution, with no imported legacy ledger.
- OrgTools: core union merge, excluding extracted GTD tools and old ledger glue.
- NightshiftGates: core awake-time bounds; old/extracted runner gates archived.
- Dates: core weekday, rewrite and relative-date logic; extracted module validators archived.

The unchanged snapshot preserves every retired section. No theorem statements
were weakened to make retirement compile; retained proofs were not rewritten.
OrgTransaction now correctly points to the historical lock model and states
the cooperative lock assumption separately. The active manifest has a live
source dependency for every model, with no empty coverage entries.

Test-first evidence: `tests/test_v3_active_coverage.py` initially failed both
checks (legacy library still active; archive absent). After retirement, both
pass: active imports exactly match the manifest, dependencies exist, no
legacy imports remain, and every original archive file matches its digest.
This structural check does not claim source-to-model refinement.

Final active gate: build/gaps/axioms/drift pass, 1,063 audited constants and
zero disallowed-axiom users. Historical build/gap/axiom gate: 2,580 constants,
zero disallowed-axiom users; drift intentionally not checked against live code.
The unchanged projector promise eval plus both structural archive tests pass
(3 tests). Historical tests referencing
removed Python code are preserved as evidence, not silently counted as rerun.
