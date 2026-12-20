# v3 policy and algorithm verification findings

Target main: `7ba586cf727a8a05adc8351b7b67fbdf48eb61ac`.
The initial audit catches URL parser ValueError alongside ShellParseError in
`policy/policy_engine.py` and returns the existing DENY decision. Owner decision
A1 additionally refuses unresolved network arguments for applicable host-scoped
rules, as described below. All replays used fixture data, fake network commands or in-memory
operations; no remote service was contacted.

## Confirmed and fixed: malformed URL yielded no policy decision

Before: `evaluate(Action("Bash", command="curl http://[bad"), fixture_rules)`
raised `ValueError: Invalid IPv6 URL`. The engine's declared fail-closed
decision contract was violated. The CLI's `_cmd_check` and `_cmd_explain` also
propagated the exception rather than emitting a DENY JSON decision.

The outer `tool_policy.evaluate_hook` already catches all exceptions at line
973 and returns `deny_output`; this was **not** evidence of fail-open hook
authorization. The change is a narrow correction to the direct engine/CLI API.

Test-first evidence: `v3-policy-algos-regressions-before.log` records both
requested safe behaviors failing before the edit. After the one-line source
change, the URL regression passes (`v3-policy-algos-regressions-after.log`),
and the collected replay suite includes three malformed URL cases. Proof:
`V3Policy.url_error_conversion_refuses`. Mutation: change the URL-error branch
to the caller's default effect; the theorem fails at its own declaration.

## Confirmed and fixed: dynamic host was invisible to restricted-host rules

**Owner decision (2026-12-20, board A1):** refuse unresolved network destinations
when host restrictions apply (option A). **Decision A1 APPLIED.** The original
counterexample below now returns DENY. The existing parser is unchanged; the
engine conservatively marks expansions in recognized network-command arguments
as unknown, checks every non-host rule gate, and converts applicable host-scoped
rules to DENY before normal effect selection.

Fixture policy: DENY `restricted_hosts: [blocked.invalid]` for Bash, with a
separate general Bash ALLOW. Command:

```text
env HOST=blocked.invalid sh -c 'ssh "$HOST"'
```

Before application, the real extractor returned no hosts and the real policy
engine returned ALLOW. After application, the literal extractor still cannot
resolve the target, but the engine returns DENY under the restricted rule.
The replay executes `/usr/bin/env` and `/bin/sh` with a PATH containing **only
a disposable fake ssh** which prints its arguments. The actual argument is
`blocked.invalid`; no network call occurs. Updated proof:
`V3Policy.dynamic_target_refused`; replay:
`test_dynamic_host_counterexample_is_now_refused_without_network`.

This finding is scoped to the unified policy engine and the stated fixture
configuration. It is not a claim that the installed host has those policies,
that containment is disabled, or that the full guard stack authorizes it.
There is no `.datacore/policy/` directory in this checkout.

Unknown is distinct from an empty target set. DENY, ASK, and ALLOW rules with
host predicates all refuse unknown targets when their other gates match.
Without an applicable host-scoped rule, existing behavior is preserved. The
classifier recognizes the existing network executable set and Git network
subcommands; it is not a complete shell interpreter. Since shlex removes
quoting, literal dollars and expansions in non-host network arguments may also
be refused conservatively. Dynamic executables, implicit Git remotes, shell
functions and unrecognized network programs remain outside this classifier's
guarantee; the audit does not claim complete shell containment.

The former explicit red regression file is now named
`tests/test_v3_policy_algos_regressions.py` and is collected normally. Before the
fix, the expanded suite produced 15 failures / 14 passes; afterward the combined
policy/algorithm replay, policy engine, and decision-regression run produced
**569 passed**. See `apply-policy.md` for commands, review and mutation results.

## Claims proved or scoped

| Candidate | Verdict | Proofs / concrete correspondence |
|---|---|---|
| ABAC deny precedence, parse/path failure, defaults, gates | REFUTED: suspected precedence defect does not occur for loader-valid rules | `deny_wins`, `matching_deny_overrides`, `ask_beats_allow`, `parser_error_refuses`, `path_error_refuses`, `no_match_uses_default`, `allow_positive_reachable`, `capability_layer_excluded`, `match_needs_all_gates`; live tests enumerate effect lists of length 0–4 and all defaults. |
| Loader invalid effect and duplicate mapping | REFUTED for modelled checks | `loader_unknown_effect_refused`, `duplicate_mapping_refused`; real YAML loader replays. Effect theorem assumes normalized input and rules accepted by loader; directly constructing an invalid Python Rule is outside the enum model. |
| Shell prefix and target classification | Proved local behavior, completeness **not proved** | `assignments_not_executables`, `keyword_prefix_preserves_command`, `command_positive_reachable`, `literal_restricted_host_matches`, `dynamic_target_refused`, `unknown_effect_is_deny`, `unrestricted_dynamic_preserves_effect`, `literal_safe_target_reachable`, `unrelated_rule_does_not_refuse`; wrapper/nested/literal/unknown fixture replays. These are not a full POSIX parser proof. |
| HLC | REFUTED: monotonic/causal claim holds in branch model | `tick_advances`, `receive_dominates`; all 1,024 small integer tuples replayed against real HLC including backward wall clocks and negative constructor values. Integer pair advance implies advance regardless of actor comparison. No string-sort or snapshot claim. |
| Lease acquisition and fencing | REFUTED: active competing holder and stale/expired token refused | `active_other_holder_refused`, `acquired_token_increases`, `stale_or_expired_refused`, `lease_positive_reachable`; real same-holder renewal also invalidates the previous token. Sequential LeaseTable only; durable store atomicity and real-time races are separate proof obligations. |
| Nonce persistence | REFUTED under explicit atomic-store contract | `nonce_replay_refused`, `nonce_storage_error_refused`, `capability_replay_refused`, `capability_scope_action_required`, `capability_positive_reachable`; SQLite registry reopened between consumptions rejects duplicate; injected exceptions and non-None return refuse. No cryptographic hardness or primitive implementation claim. |
| Optional nonce store / exact expiry | DOWNGRADED to explicit API behavior | `capability_without_registry_repeatable`; real `_check_claims` accepts twice when no registry is supplied and accepts `expires_at == now`. Existing tests exercise optional nonces. Single-use must never be cited without the supplied-store hypothesis. |
| Circuit breaker | REFUTED in sequential model | `half_open_single_probe`, `open_cooldown_refuses`, `half_open_failure_reopens`, `success_resets`, `breaker_probe_reachable`; real open→half-open→failure→open→success sequence replayed. No thread-safety claim. |
| DAG ordering | Proved generic dependency-order safety, bounded exhaustive check | `ready_requires_every_dependency`, `topo_preserves_dependency_order` prove every successful arbitrary-fuel run extends the initial history with prerequisites already present. `three_vertex_topo_sound`, `topo_cycle_rejected`, `topo_dependencies_first` provide kernel-checked bounded and reachability cases. Live code tested against all permutations of all 512 three-vertex graphs, including cycles/self-loops, plus generator dependencies and dependency-only nodes. Python heap/indegree refinement, unbounded cycle completeness, and arbitrary graph termination are **not proved**. |

## Verification commands and actual results

From `.datacore/specs/datacore-lean/`:

```text
lake env lean DatacoreSpec/V3Policy.lean
lake env lean DatacoreSpec/V3Algorithms.lean
python3 v3_policy_algos_mutations.py
```

Both files compile without errors. Initial mutation results were 39/39;
after owner decision A1, **43/43 explicit theorems killed** by semantic
definition mutations (21 policy and 22 algorithms).
`v3_policy_algos_mutations.json` records every theorem, replacement, passing
baseline and error diagnostic inside the target theorem's line span. The
runner rejects failures only in another theorem or parser, and asserts that
every explicit theorem has a mutation case. Source/model fingerprints are in
`v3-policy-algos-sources.json`.

Live replay suite after the URL fix: **526 passed** (524 before the additional
two malformed-URL cases). Combined replay + existing `test_policy_engine.py`,
`test_algos.py`, `test_storage_protocols.py`: **557 passed** in a disposable
home/nonce-store fixture (`v3-policy-algos-tests-isolated.log`). The first
combined attempt had 555 passes and two readonly-state failures because
existing `test_algos.py` targets the default home nonce DB and ledger lock
folder; both writes were denied. Its log is retained as
`v3-policy-algos-tests.log`. The rerun patched `Path.home` within the test
process to a TemporaryDirectory and set the nonce DB explicitly; it did not
change runtime guards, the real home variable, or any production policy.

Commands from the repository root:

```text
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_policy_algos_replay.py
.datacore/venv/bin/python -m pytest -q .datacore/specs/datacore-lean/tests/test_v3_policy_algos_regressions.py
```

The second command originally reported one failure and one pass. Its expanded,
normally collected successor now passes all 29 cases after applying A1. Full
repository suite and combined axiom audit belong to the coordinating audit,
not this cluster's targeted run.
