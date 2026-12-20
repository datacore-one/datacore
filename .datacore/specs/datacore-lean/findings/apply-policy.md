# Applied policy decision and code review

**Decision A1: APPLIED.** Unresolved expansion syntax in recognized network
commands becomes unknown, and an applicable host-scoped rule returns DENY.
All non-host rule gates still apply; ordinary literal destinations, local
prose, non-network Git commands and actions with no host restriction retain
their earlier decisions. No shell variable is evaluated by the engine.

## Production change

Only `policy/policy_engine.py` changed for this decision. The existing parsed
command list, network executable set, Git subcommand scanner, rule predicates
and effect-precedence path are reused. Unknown uses `None`, distinct from a
known empty host set. `_rule_effect` ranks the existing rules, and
`_rule_decision` materializes only the winning Rule-to-Decision conversion;
there is no separate policy evaluator or additional shell parser.

The explicit parser boundary remains: arbitrary shell expansion, dynamic
executables, shell functions, unrecognized network programs, configured Git
remote names and full containment are not proved. Quoting is stripped by
shlex, so expansion-looking literals and expansions in non-host arguments of
network commands can be conservatively refused. This is the chosen refusal
policy's compatibility tradeoff, not bounded expansion analysis.

## Test-first evidence

Before implementation, `tests/v3_policy_algos_regressions.py` reported **15
failed, 14 passed**. Log: `apply-policy-regressions-before.log`. Its final name
is `tests/test_v3_policy_algos_regressions.py`, so the 29 cases are now collected
by ordinary pytest. It tests the original fake-ssh replay, direct/nested and
wrapper variables, command substitution, mixed literal/dynamic commands,
network options, Git targets, non-host gate exclusions and positive cases.

The old characterization test in `test_v3_policy_algos_replay.py` was renamed
to `test_dynamic_host_counterexample_is_now_refused_without_network` and now
expects DENY, as explicitly authorized. The fake ssh still confirms the actual
expanded argument without any network operation. No promise eval was changed.

Final targeted command from the Data root:

```text
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_policy_algos_regressions.py .datacore/lib/tests/test_policy_engine.py .datacore/specs/datacore-lean/tests/test_v3_policy_algos_replay.py
569 passed in 2.78s
```

Output is retained in `apply-policy-tests.log`. The final run includes existing
CLI integration and parser cases, function-size and complexity limits, and the
1,000-evaluation performance check. `git diff --check` on the changed production
and existing test files passed.

## Lean and mutations

`lake env lean DatacoreSpec/V3Policy.lean` passes. The old unsafe dynamic-target
witness is replaced by `dynamic_target_refused`; the literal-host matching
definition now distinguishes unknown from known absence. New theorems check
unknown effect conversion, unrestricted behavior, safe literals and unrelated
rule scope. The model's scope input explicitly includes all non-host gates.

`python3 .datacore/specs/datacore-lean/v3_policy_algos_mutations.py` reports
**43/43** killed semantic mutants: 21 policy and 22 unchanged algorithm
theorems. Logs: `apply-policy-mutations.log`, `v3_policy_algos_mutations.json`.
An initial run correctly rejected the old literal-host mutant as ineffective
under the new unknown semantics (42/43); the replacement mutates literal
membership itself and fails in the named theorem. No proof-body, parse-only,
or unrelated-error mutations are counted.

## Simplicity and optimization review

The first implementation added a second classifier in shell_ast. Review removed
it and reused the engine's existing Git scanner; `shell_ast.py` is unchanged.
Rule-to-decision conversion is centralized in the normal effect selection
instead of a second policy loop. Independent review found that eagerly
materializing a Decision for every matching rule doubled a 100-rule benchmark.
That was corrected: matching keeps Rule objects, ranking uses the effective
effect, and only the winner becomes a Decision. A same-process five-repeat
benchmark of 1,000 evaluations with 100 matching rules measured best times
of 0.0455 seconds for the original baseline and 0.0486 seconds for the final
code (about 7% overhead, rather than the earlier doubling). Samples are saved
in `apply-policy-benchmark.json`; this is a local microbenchmark, not a
production throughput claim.

Production code grows by **11 counted lines**
(499 to 510 across the package; 18 physical net lines in policy_engine.py,
including spacing and comments). No cache, service, dependency or new parser
was introduced.

The pre-existing ordinary PoC architecture test allowed 500 total nonblank,
noncomment lines, leaving one spare line before this approved behavior change.
After the coordinator reviewed the minimal diff, that aggregate budget changed
to **510**, with an explanatory comment. The existing per-function maximum of
50 lines, strict complexity maximum of 10 and performance threshold are
unchanged and pass. This explicit small budget update avoids unrelated
refactoring or code compression merely to hide necessary logic.

No additional defect found in this slice's final self-review after the
allocation correction. The independent final review and whole-project
build/test results belong to the coordinator.
