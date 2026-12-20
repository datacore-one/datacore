#!/usr/bin/env python3
"""Compile baseline and semantic mutants; require an error inside EACH target theorem.

No proof text is mutated. Each exact replacement affects a model definition.
No production source is mutated. JSON reports named theorem failure spans, so
an unrelated parse error or a failed helper lemma cannot count as a killed test.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parent
CASES = {
    "V3Algorithms": [
        ("tick_advances", "else ⟨c.pt, c.lc + 1⟩", "else ⟨c.pt, c.lc⟩"),
        ("receive_dominates", "then max a.lc b.lc + 1", "then max a.lc b.lc"),
        ("active_other_holder_refused", "c.holder != holder", "c.holder == holder"),
        ("acquired_token_increases", "now + ttl, epoch + 1", "now + ttl, epoch"),
        ("stale_or_expired_refused", "c.token == token && c.expires > now", "c.expires > now"),
        ("lease_positive_reachable", "c.expires > now && c.holder != holder", "c.expires >= now && c.holder != holder"),
        ("nonce_replay_refused", "storageOk && !(seen.contains nonce)", "storageOk"),
        ("nonce_storage_error_refused", "storageOk && !(seen.contains nonce)", "!(seen.contains nonce)"),
        ("capability_replay_refused", "if useStore then consume seen nonce storageOk else some seen", "if useStore then some seen else some seen"),
        ("capability_scope_action_required", "|| !sameScope || !sameAction", ""),
        ("capability_without_registry_repeatable", "expires < now", "expires ≤ now"),
        ("capability_positive_reachable", "then consume seen nonce storageOk else some seen", "then none else some seen"),
        ("half_open_single_probe", "else (b, false)", "else (b, true)"),
        ("open_cooldown_refuses", "now - b.openedAt ≥ timeout", "True"),
        ("half_open_failure_reopens", "b.state = .halfOpen ∨ n ≥ threshold", "n ≥ threshold"),
        ("success_resets", "failures := 0, state := .closed", "failures := b.failures, state := .closed"),
        ("breaker_probe_reachable", "now - b.openedAt ≥ timeout", "now - b.openedAt > timeout"),
        ("ready_requires_every_dependency", "(deps node).all (done.contains ·)", "true"),
        ("topo_preserves_dependency_order", "pending.find? (ready deps done)", "pending.find? (fun _ => true)"),
        ("three_vertex_topo_sound", "pending.find? (ready deps done)", "pending.find? (fun _ => true)"),
        ("topo_cycle_rejected", "pending.find? (ready deps done)", "pending.find? (fun _ => true)"),
        ("topo_dependencies_first", "pending.find? (ready deps done)", "pending.find? (fun _ => true)"),
    ],
    "V3Policy": [
        ("url_error_conversion_refuses", "| .urlValueError => .deny", "| .urlValueError => defaultEffect"),
        ("deny_wins", "| .deny, _ | _, .deny => .deny", "| .deny, _ | _, .deny => .allow"),
        ("parser_error_refuses", "if !parseOk || !pathOk then", "if !pathOk then"),
        ("path_error_refuses", "if !parseOk || !pathOk then", "if !parseOk then"),
        ("matching_deny_overrides", "else (winner matched).getD defaultEffect", "else defaultEffect"),
        ("ask_beats_allow", "| .ask, _ | _, .ask => .ask", "| .ask, _ | _, .ask => .allow"),
        ("no_match_uses_default", "else (winner matched).getD defaultEffect", "else (winner matched).getD .deny"),
        ("allow_positive_reachable", "else (winner matched).getD defaultEffect", "else defaultEffect"),
        ("capability_layer_excluded", "!m.capability && m.tool", "m.tool"),
        ("match_needs_all_gates", "m.host && m.path && m.git", "m.host && m.git"),
        ("loader_unknown_effect_refused", "then some .allow else none", "then some .allow else some .allow"),
        ("duplicate_mapping_refused", "hasFiles && uniqueKeys && validHeader", "hasFiles && validHeader"),
        ("assignments_not_executables", "| .keyword :: rest | .assignment :: rest => dropPrefix rest", "| .keyword :: rest => dropPrefix rest"),
        ("keyword_prefix_preserves_command", "| .keyword :: rest | .assignment :: rest => dropPrefix rest", "| .assignment :: rest => dropPrefix rest"),
        ("command_positive_reachable", "| .keyword :: rest | .assignment :: rest => dropPrefix rest", "| .keyword :: rest => dropPrefix rest"),
        ("literal_restricted_host_matches", "| some host => restricted.contains host", "| some _ => false"),
        ("dynamic_target_refused", "| none => true", "| none => false"),
        ("unknown_effect_is_deny", "then .deny else effect", "then effect else effect"),
        ("unrestricted_dynamic_preserves_effect", "!restricted.isEmpty && target == .dynamic", "target == .dynamic"),
        ("literal_safe_target_reachable", "| some host => restricted.contains host", "| some _ => true"),
        ("unrelated_rule_does_not_refuse", "if scope && restrictedMatch", "if restrictedMatch"),
    ],
}


def compile_file(path):
    result = subprocess.run(["lake", "env", "lean", str(path)], cwd=PROJECT,
                            capture_output=True, text=True, timeout=90)
    return result.returncode, result.stdout + result.stderr


def theorem_spans(source):
    declarations = list(re.finditer(r"^(?:theorem|def|structure|inductive|end)\s+(\w+)", source, re.M))
    spans = {}
    for i, match in enumerate(declarations):
        if match.group().startswith("theorem "):
            start = source.count("\n", 0, match.start()) + 1
            end = (source.count("\n", 0, declarations[i + 1].start()) + 1
                   if i + 1 < len(declarations) else len(source.splitlines()) + 1)
            spans[match.group(1)] = (start, end)
    return spans


def main():
    report = []
    with tempfile.TemporaryDirectory(prefix="datacore-v3-policy-algos-mutants-") as temp:
        for model, mutations in CASES.items():
            path = PROJECT / "DatacoreSpec" / f"{model}.lean"
            source = path.read_text()
            baseline_rc, baseline_output = compile_file(path)
            if baseline_rc:
                raise RuntimeError(f"baseline failed: {path}\n{baseline_output}")
            spans = theorem_spans(source)
            assert set(spans) == {name for name, _, _ in mutations}, (model, set(spans))
            for name, old, new in mutations:
                assert source.count(old) == 1, (name, old, source.count(old))
                mutant_source = source.replace(old, new)
                mutant = Path(temp) / f"{model}_{name}.lean"
                mutant.write_text(mutant_source)
                rc, output = compile_file(mutant)
                errors = [int(n) for n in re.findall(r":(\d+):\d+: error:", output)]
                lo, hi = theorem_spans(mutant_source)[name]
                killed = rc != 0 and any(lo <= line < hi for line in errors)
                row = dict(model=model, theorem=name, mutation={"from": old, "to": new},
                           baseline_pass=True, mutation_fail=killed, theorem_lines=[lo, hi - 1],
                           diagnostic=output[-5000:])
                report.append(row)
                print(f"{'KILLED' if killed else 'MISSED'} {model}.{name}", flush=True)
    out = PROJECT / "findings" / "v3_policy_algos_mutations.json"
    out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{sum(r['mutation_fail'] for r in report)}/{len(report)} named theorem mutations killed: {out}")
    return 0 if all(r["mutation_fail"] for r in report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
