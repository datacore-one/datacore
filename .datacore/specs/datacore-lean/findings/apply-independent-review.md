# Independent review of the decision implementation

Reviewed the actual working-tree production diff against main, without changing
production code or tests. Scope: taskledger, unified policy engine, inbox merge
callers, ledger sync inspection and the runner snapshot correction. Read their
callers, ordinary regression tests and the affected v3 model boundaries.

## Stage 1: agreement with the owner decisions

- The active build no longer imports the retired ledger. Its model list has
  live dependencies, and the historical source manifest preserves the original
  tree independently. The structural coverage tests pass.
- The low-level inbox merge remains unchanged apart from its precondition
  documentation. Both production callers validate IDs using the same splitter;
  invalid input follows existing review/general-merge paths. The current
  no-resurrection guarantee is deliberately limited to validated input.
- The old-inode final-scan/retirement path is unchanged, as the owner selected.
- Restricted-host rules refuse unresolved arguments in recognized network
  commands. All non-host rule gates still apply, and the refusal participates
  in ordinary deny precedence. Parser completeness remains explicitly outside
  the model; conservative rejection can also affect non-host dynamic arguments.
- Local recurrence uses the existing ledger lock around the entire state
  read/append/reread/successor sequence. It uses an unlocked creation helper
  inside that lock, preserving key checks and avoiding a nested flock. No
  second lease, storage layer or cross-host protocol was added.

No blocking mismatch with the selected decisions was found in this review.

## Stage 2: correctness, integration and code size

No new correctness regression was found within the inspected boundaries.
The runner now supplies approval, execution and acceptance/publication with
one event snapshot. The ledger sync helper propagates unknown Git inspection
results to its actual caller; it does not turn failure into a clean result.
The inbox duplicate check must use the inbox splitter: the existing generic
drawer-only scanner would miss inputs that this merge accepts. Its small
helper is justified reuse rather than a second parser. The ordinary policy
architecture test still checks function size, complexity and evaluation speed.

One concrete optimization was identified and sent to the coordinator:
`policy_engine.evaluate` initially built a Decision for every matching Rule,
then selected the strongest. The former implementation allocated only one.
A disposable in-process benchmark of 100 matching rules and 1,000 evaluations
(median of three, no command parsing or I/O) measured 0.0446 seconds at main
versus 0.0950 seconds for that initial implementation, about 2.13 times as long.
This is a synthetic workload, not a production latency estimate.

Recommended small change: retain Rules through winner selection, rank each by
its effective effect (DENY for an unresolved applicable host rule), then build
the single winning Decision. This preserves current precedence and explanation
without extra parsing, a cache or a framework. The coordinator owns applying
and rechecking this optimization; these numbers describe the reviewed initial
implementation, not a claim about a later revision.

Existing limitations remain: local recurrence serialization is not a two-event
crash transaction or cross-host idempotence; unknown-shell classification is
not a full shell interpreter; no production incident rate was established.
No change to these contracts is implied by passing the focused tests.

## Independently executed checks

```text
.datacore/venv/bin/python -m pytest -q \
  .datacore/specs/datacore-lean/tests/test_v3_recurrence_review.py \
  .datacore/specs/datacore-lean/tests/test_v3_inbox_contract.py \
  .datacore/specs/datacore-lean/tests/test_v3_policy_algos_regressions.py \
  .datacore/specs/datacore-lean/tests/test_v3_ledger_runner_replays.py \
  .datacore/lib/tests/test_policy_engine.py
63 passed in 0.87s

.datacore/venv/bin/python -m pytest -q \
  .datacore/specs/datacore-lean/tests/test_v3_active_coverage.py \
  .datacore/lib/tests/test_gitsync.py \
  -k 'duplicate or inbox or active_models or historical_snapshot'
8 passed, 94 deselected in 1.12s
```

No promise eval was changed, weakened, skipped or deleted. No live task,
network service or credential store was used. Full-suite and final model
mutation results are the coordinator's separate verification responsibility.

## Final follow-up review after optimization

Re-read the final policy implementation. It now keeps the matching Rules,
selects the winner using `_rule_effect`, and constructs exactly one winning
Decision. `_rule_effect` is also reused by `_rule_decision`, so the priority and
reported result cannot drift through separate effect-selection implementations.
The unknown-target reason is retained. No cache, extra parser or alternate
policy pipeline was added. No correctness regression was found in the change.

Repeated the same synthetic benchmark against main: median 0.0451 seconds
for main and 0.0470 seconds for the optimized implementation (1,000 evaluations,
100 matching rules, three repetitions), about 1.04 times main instead of the
initial 2.13 times. This supports removing the allocation overhead; it is not
a production performance guarantee.

Also inspected the archived projector compatibility link. The unchanged
protected promise eval explicitly builds `DatacoreSpec.Projector`, so the old
module path now links to the byte-preserved historical source. It is absent
from active root imports and `verify.yaml`; its historical theorem constants
do not enter the root's active axiom count. The explicit build succeeds without
changing the promise eval. The general gap scanner still traverses this
symlink, so documentation should say it is outside the default build and
current coverage, rather than outside every active checker operation.

Independent final command:

```text
.datacore/venv/bin/python -m pytest -q \
  .datacore/lib/tests/test_policy_engine.py \
  .datacore/specs/datacore-lean/tests/test_v3_policy_algos_regressions.py \
  .datacore/specs/datacore-lean/tests/test_v3_active_coverage.py \
  .datacore/evals/ledger-upgrade/phase4/test_promise_TSK11_o4_projector_formal.py
46 passed in 4.18s
```

**Final review verdict:** the identified allocation overhead is resolved;
no blocking correctness, policy-selection or integration issue remains in the
reviewed changes. No further production abstraction was justified by this
review. Scope and historical/active distinctions above remain important.
