"""Semantic model mutations: every explicit theorem must reject a relevant change.

Run with Python from any directory. Mutants are temporary copies; source and
theorem statements/proofs stay untouched. Failure must occur inside the named
theorem, not just anywhere in the file. JSON evidence is written to findings/.
"""
from pathlib import Path
import json
import re
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parents[1]
CASES = {
    "V3Ledger": {
        "closed_blocks_set": ("if final t.status && !e.reopen", "if false && !e.reopen"),
        "self_done_refused": ("e.status == some .done && sameActor t.worker w", "false"),
        "occupied_claim_unchanged": ("else if t.holder.isNone", "else if true"),
        "closed_claim_unchanged": ("if final t.status then t", "if false then t"),
        "foreign_release_unchanged": ("if t.holder == some w", "if true"),
        "release_keeps_worker": ("{t with holder := none}", "{t with holder := none, worker := none}"),
        "open_claim_reachable": ("else if t.holder.isNone", "else if false"),
        "independent_close_reachable": ("if final status then none", "if false then none"),
        "reopen_reachable": ("final t.status && !e.reopen", "final t.status"),
        "actor_not_host_controls_review": ("w.actor == writer.actor", "w == writer"),
        "refused_done_still_repeats": ("closing requested && hasRepeat", "closing requested && before.worker.isNone && hasRepeat"),
        "resulting_state_mismatch_cannot_repeat": ("&& after.status == requested", "&& true"),
        "accepted_close_repeats": ("&& after.status == requested", "&& false"),
        "repeated_close_no_duplicate": ("&& !closing before.status", "&& true"),
        "interleaved_refusal_can_duplicate_successor": ("if createsRepeatFixed before after .done true true then", "if createsRepeatFixed before after .done true true && successors == 0 then"),
        "serialized_closes_at_most_one": ("(after, finishRepeatCount state.1 after state.2)", "(state.1, finishRepeatCount state.1 after state.2)"),
        "serialized_refusal_then_owner_creates_one": ("(after, finishRepeatCount state.1 after state.2)", "(state.1, finishRepeatCount state.1 after state.2)"),
        "rewrap_preserves_command": ("{e with seq := seq, clock := clock, previous := previous}", "{e with seq := seq, clock := clock, previous := previous, command := {e.command with id := e.command.id + 1}}"),
        "unknown_inspection_allowed_historically": ("(badPaths.getD []).isEmpty", "(badPaths.getD [1]).isEmpty"),
        "unknown_inspection_refuses": ("| none => false", "| none => true"),
        "clean_inspection_reachable": ("| some paths => paths.isEmpty", "| some paths => false"),
        "nonempty_inspection_refuses": ("| some paths => paths.isEmpty", "| some paths => true"),
    },
    "V3Runner": {
        "creator_cannot_self_approve": ("if !e.person && e.who == s.creator", "if false"),
        "standing_stamp_not_fresh": ("else if e.token.isSome && e.token == s.standing && !e.person", "else if false"),
        "repeat_needs_source": ("sourceOK && (sameRunner || person)", "sameRunner || person"),
        "repeat_needs_trusted_creator": ("sourceOK && (sameRunner || person)", "sourceOK"),
        "edit_invalidates_old_approval": ("if e.contentChange && !e.person then idx", "if false then idx"),
        "person_reapproval_reachable": ("else e.namesPerson || e.cosAllowed", "else false"),
        "plans_cannot_review": ("else if planOnly then .plan", "else if planOnly then .review"),
        "fenced_cannot_review": ("else if !fenceValid then .held", "else if false then .held"),
        "escaped_cannot_review": ("if escaped then .held", "if escaped then .review"),
        "review_reachable": ("else .review", "else .held"),
        "stale_token_preserves_bytes": ("&& l.token == token", "&& true"),
        "expired_preserves_bytes": ("&& now < l.expires", "&& true"),
        "wrong_holder_preserves_bytes": ("l.holder == holder &&", "true &&"),
        "valid_publication_reachable": ("if validates lease holder token now then new", "if false then new"),
        "external_success_requires_callback": ("exactTrue && callbackRan", "exactTrue || callbackRan"),
        "stale_check_can_review": (": Bool := selectedCheck", ": Bool := _currentCheck"),
        "snapshot_check_used": (": Bool := snapshotCheck", ": Bool := _selectedCheck"),
        "failed_snapshot_cannot_review": (": Bool := snapshotCheck", ": Bool := _selectedCheck"),
    },
}


def main():
    results = []
    with tempfile.TemporaryDirectory(prefix="v3-ledger-runner-mutants-") as temp:
        for model, mutations in CASES.items():
            path = PROJECT / "DatacoreSpec" / f"{model}.lean"
            original = path.read_text()
            explicit = re.findall(r"^theorem (\w+)", original, re.M)
            assert set(explicit) == set(mutations), (model, set(explicit) ^ set(mutations))
            clean = subprocess.run(["lake", "env", "lean", str(path)], cwd=PROJECT, capture_output=True, text=True)
            assert clean.returncode == 0, clean.stdout + clean.stderr
            for name, (old, new) in mutations.items():
                assert original.count(old) == 1, (name, old, original.count(old))
                source = original.replace(old, new)
                mutant = Path(temp) / f"{model}_{name}.lean"
                mutant.write_text(source)
                run = subprocess.run(["lake", "env", "lean", str(mutant)], cwd=PROJECT, capture_output=True, text=True)
                lines = source.splitlines()
                start = next(i for i, line in enumerate(lines, 1) if line.startswith(f"theorem {name} ") or line.startswith(f"theorem {name} :"))
                end = next((i for i in range(start + 1, len(lines) + 1) if re.match(r"^(theorem|def|structure|inductive|end)\b", lines[i - 1])), len(lines) + 1)
                errors = [int(x) for x in re.findall(r":(\d+):\d+: error:", run.stdout + run.stderr)]
                killed = run.returncode != 0 and any(start <= line < end for line in errors)
                results.append({"model": model, "theorem": name, "mutation": [old, new],
                                "killed_at_named_theorem": killed, "exit_code": run.returncode,
                                "diagnostic": (run.stdout + run.stderr)[:2000]})
                print(f"{'KILLED' if killed else 'MISSED'} {model}.{name}", flush=True)
    evidence = PROJECT / "findings" / "v3-ledger-runner-mutations.json"
    evidence.write_text(json.dumps({"total": len(results), "killed": sum(x['killed_at_named_theorem'] for x in results), "results": results}, indent=2) + "\n")
    assert all(x["killed_at_named_theorem"] for x in results), "mutation survived or failed outside the named theorem"


if __name__ == "__main__":
    main()
