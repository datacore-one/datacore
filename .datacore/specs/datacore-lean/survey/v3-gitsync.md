# v3 sync and semantic Org merge survey

Target: main `7ba586cf727a8a05adc8351b7b67fbdf48eb61ac`.
Read `gitsync.py`, `gitsync_ops/{merge,sync}.py`, `algos/{sync_fsm,org_tree_merge}.py`,
existing `test_gitsync.py`, `test_algos.py`, and the sync promise evals (read-only).
Model ownership: `DatacoreSpec/V3GitSync.lean`.

| Priority | Candidate and source | Quoted claim / mechanism | Risk and model size | Outcome |
|---|---|---|---|---|
| 1 | Live writer preservation, `gitsync_ops/merge.py:449-469`, `carry_over:399-411` | “keeping every edit a writer made after `old`”; old inode is hard-linked, scanned, scanned again after sleep, then removed if last scan had no unmatched edit | Silent loss of a journal/ledger writer's append; S interleaving model; arbitrary file operations remain external | Confirmed counterexample: append between last scan and cleanup is lost; owner decision on writer coordination/retention |
| 2 | Processed inbox entry never returns, `gitsync_ops/merge.py:223-249` | “a processed entry, removed on the other side, never comes back”; exact base blocks excluded, then remote IDs excluded, then remaining local blocks appended | Reopens processed work; S list model, parser/newline normalization external | Proved with unique local IDs and base-block preservation; confirmed counterexample for duplicate local ID |
| 3 | Normal sync conflict and loss refusal, `gitsync_ops/sync.py:131-166,199-242` | “unresolved conflict requires human review” (`algos/sync_fsm.py:49`); “incoming loss held for a person” (`sync.py:182`) | Publishing unsafe changes; S action/attempt model, external Git operations supplied as results | Proved refusal for normal path and successful attempted push requires successful push result; fallback ledger publication is separate |
| 4 | Semantic delete/modify preservation, `algos/org_tree_merge.py:236-273` | `_merge_one_sided`: unchanged survivor is deleted; changed survivor is rendered and a `node` conflict is appended. Existing `test_org_tree_3way_merge_clean_and_conflict` explicitly asserts “must preserve surviving modification and report conflict” | Lost task edit when peer deletes it; S optional-node model, rendering abstracted | Proved changed survivor preserved/reported and unchanged survivor removed |
| 5 | Scalar conflict detection, `algos/org_tree_merge.py:100-106` | “AST-level 3-way Org-mode tree merge keyed by :ID: with conflict reporting” (`org_tree_merge.py:1`) | Silent loss of divergent field edit; S equality model | Proved exact conflict predicate and unilateral edit preservation |
| 6 | Stage preservation, `gitsync_ops/merge.py:439-446` | “what someone else staged stays staged”; update entry only when current index OID equals old HEAD OID | Sync overwrites another writer's staged changes; S equality model | Proved for the index snapshot; concurrent index writes after the snapshot remain unproved |
| 7 | FSM and tree-OID shortcut, `algos/sync_fsm.py:58-79` | “six mutually exclusive FSM states”; “Pure FSM transition with O(1) Merkle tree-OID short-circuit” | Equal trees can still have unpushed commit history; S finite Boolean abstraction of positive ahead/behind counts | Proved conflict priority, all six actions reachable, identical tree does not hide unpushed commits |
| 8 | Full Org tree reconstruction, `algos/org_tree_merge.py:276-555` | “Derive heading star levels from the resolved parent forest so Org re-parses the exact tree” (`:437`) | Wrong nesting or reordered tasks; L parser/forest/render model | Surveyed; not proved by the scalar/node model. Existing tests run, but not a formal end-to-end AST correctness claim |
| 9 | Code repository update-only route, `gitsync_ops/sync.py:371-397` | “Never commits work or pushes.” | Publishing a code repository or including uncommitted changes | Surveyed and existing tests run. No new complete call-graph proof; depends on helpers and Git effects |

The normal sync hold cannot imply “no publication anywhere”: `_sync_locked_repo`
explicitly calls `push_ledger` on blocked online space sync (`sync.py:410-411`).
This is a documented separate route, not a bypass inferred solely from the FSM.

No proof or experiment assesses Git hash collision resistance or cryptographic
hardness. OIDs are opaque equality values.
