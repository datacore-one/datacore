# Reconciliation of the three drifted models

Target: main `7ba586cf`. Release tag `v3.0.0` is earlier (`552eb3da`).

Application update: historical sections described below have now been removed
from active imports and preserved in `historical/v2`. The 12 new reconciliation
proofs and live sections remain; their mutation checks were rerun successfully.
See `apply-archive.md`. This document retains the original reconciliation record.

## Credentials

The facade exports preserve the verifier selection, canonical variable and
lock identity, duplicate-key parsing, environment precedence, and verdict
branches modelled previously. Implementation dependencies now explicitly
include `cred_broker/{models,manager_ops,resolve,verify,env_stores}.py`.
The verifier model assumes the OAuth resolver that the facade supplies;
calling the package verifier without that optional resolver is outside it.

The old theorem `get_agrees_with_doctor` compares uncached verifier calls.
It does not establish that the full commands agree after a cache hit.
`manager_ops.run_get` skips verification on a matching unexpired cache entry,
including under strict mode. Added the actual cache branch (`serveV3`) and
cache acceptance predicate (`cacheHitV3`). Proved binding, future/expired
rejection, strict refusal on an uncached non-ok verdict, and a reachable
cache-hit witness. The latter refutes an unconditional fresh-probe claim,
not the deliberately cached API contract. Hash properties are assumed, not
investigated. Tests use synthetic values and no network or credential stores.

## Guards

The restricted-host facade delegates to `hooks/restricted_hosts/`; these
dependency files are now in the manifest. The prior directory soundness
theorems remain conditional on parser/classifier and resolution contracts.
The old policy model's `granted` list must mean effectively covered effects
after command matching, standing grants and own-repository checks; raw
environment grant membership is insufficient. Added the live hook composition
of containment, ABAC and effect policy, proving every stage must pass and
that errors and refusals stop the call, plus successful reachability.

The injection gate intentionally releases missing spill files and ignores
unreadable state. Its coverage theorem describes the readable-state,
existing-spill path only. Historical ownership/egress/retry sections are
explicitly marked as having no v3 implementation coverage.

## Knowledge

The live context implementation is in `context/{guards,compose}.py`.
The private/shared-layer predicates survive the extraction. Added the
composer's all-output preflight, proving every selected output meets both
guards, refusal of an unsafe second output, and safe-twin reachability.
This does not prove atomic writes, concurrent path stability, registry
injection or dry-run confidentiality. Sections on deleted learning-buffer,
stream, briefing and rotation code remain clearly historical pending owner
retirement.

## Executed evidence

`tests/test_v3_reconciliation.py`: truth-table witnesses for 24 broker
branches, TTL boundaries and key/value binding, all eight hook combinations
and an exception, all context-refusal pairs, and real composer refusal before
any output write. The fake values never reach real credential or network I/O.

`tests/mutate_v3_reconciliation.py`: all 12 new explicit theorems individually
mutation-checked; clean original files required first, replacement must be
unique, and Lean must report an error inside the named theorem. Result:
12/12 killed. The mutations remove timestamp bounds, digest matching,
strict failure handling, cache short-circuiting, hook refusals, or output
preflight. Reachability theorems also fail when the successful path is removed.

Core regression run (credentials, context, credential access, restricted-host
unknown directories, tool policy, restricted-host guard and new witnesses):
487 passed in 7.90 seconds. Command uses `.datacore/venv/bin/python -m pytest`.

Historical replay problems were preserved as audit findings: the dev module's
knowledge suite cannot collect (`prune_learning_buffer` was deleted); its
guard suite assumes scripts live directly under `modules/dev/`, so it invokes
missing paths. A mixed run yielded 360 passed, 21 failed, 10 setup errors.
Those failures are not evidence that the v3 guard implementation is unsafe,
and the historical suites were not weakened or edited.
