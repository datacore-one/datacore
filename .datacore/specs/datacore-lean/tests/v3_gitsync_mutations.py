"""Mutate source definitions in scratch Lean copies and require named proof failure.

Run with Python from any directory. No repository model is changed. Each explicit
theorem must have a mutation; a syntax error or failure outside its source span
does not count as a killed mutant.
"""
import json
from pathlib import Path
import re
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parents[1]
MODEL = PROJECT / "DatacoreSpec/V3GitSync.lean"

MUTATIONS = {
    "conflict_has_priority": ("if conflicted then .hold", "if conflicted then .push"),
    "same_tree_does_not_hide_unpushed_history": ("else if ahead then .push", "else if ahead then .noop"),
    "six_actions_reachable": ("else if dirty then .commitSync", "else if dirty then .noop"),
    "normal_hold_never_publishes": ("if plan == .hold then (.blocked, false)", "if plan == .hold then (.synced, true)"),
    "normal_loss_blocks": ("else if incomingLoss then (.blocked, false)", "else if incomingLoss then (.synced, true)"),
    "normal_successful_push_requires_push_ok": ("else if pushOK then (.synced, true)", "else if !pushOK then (.synced, true)"),
    "normal_publish_reachable": ("else if pushOK then (.synced, true)", "else if pushOK then (.blocked, false)"),
    "scalar_conflict_exactly": ("else (ours, true)", "else (ours, false)"),
    "scalar_unilateral_preserved": ("else if ours = base then (theirs, false)", "else if ours = base then (ours, false)"),
    "delete_modify_preserves_and_reports": ("else (some surviving, true)", "else (none, false)"),
    "delete_unchanged_stays_deleted": ("then (none, false) else", "then (some surviving, false) else"),
    "exact_base_block_is_not_reintroduced": ("!(baseBlocks.contains e.block) &&", "true &&"),
    "published_id_is_not_duplicated": ("!(publishedIDs.contains e.id)", "true"),
    "unique_ids_prevent_resurrection": ("!(baseBlocks.contains e.block) &&", "true &&"),
    "duplicate_id_resurrection_counterexample": ("!(baseBlocks.contains e.block) &&", "!(baseBlocks.contains e.block) && e.id != 1 &&"),
    "duplicate_ids_skip_special_merge": ("if (ours.map Entry.id).Nodup then", "if True then"),
    "unique_ids_use_special_merge": ("then some (added base published ours) else none", "then none else none"),
    "checked_merge_keeps_new_capture": ("then some (added base published ours) else none", "then some [] else none"),
    "independent_staging_preserved": ("then newHead else staged", "then newHead else newHead"),
    "late_writer_after_final_scan_counterexample": ("then { s with asidePresent := false } else s", "then { s with asidePresent := true } else s"),
    "writer_before_final_scan_is_preserved": ("live := s.live + (s.oldInode - s.scanned)", "live := s.live"),
}


def main():
    source = MODEL.read_text()
    matches = list(re.finditer(r"^theorem (\w+)", source, re.M))
    names = {m.group(1) for m in matches}
    assert names == set(MUTATIONS), (names - set(MUTATIONS), set(MUTATIONS) - names)
    spans = {}
    for i, match in enumerate(matches):
        start = source[:match.start()].count("\n") + 1
        end = source[:matches[i + 1].start()].count("\n") if i + 1 < len(matches) else len(source.splitlines())
        spans[match.group(1)] = (start, end)
    results = []
    baseline = subprocess.run(["lake", "env", "lean", str(MODEL)], cwd=PROJECT, text=True, capture_output=True)
    assert baseline.returncode == 0, baseline.stdout + baseline.stderr
    with tempfile.TemporaryDirectory(prefix="v3-gitsync-mutations-") as temp:
        for name, (old, new) in MUTATIONS.items():
            assert source.count(old) == 1, (name, old, source.count(old))
            path = Path(temp) / f"{name}.lean"
            path.write_text(source.replace(old, new))
            run = subprocess.run(["lake", "env", "lean", str(path)], cwd=PROJECT, text=True, capture_output=True)
            errors = [(int(line), message) for line, message in re.findall(r":(\d+):\d+: error: ([^\n]*)", run.stdout + run.stderr)]
            start, end = spans[name]
            named = [(line, msg) for line, msg in errors if start <= line <= end]
            assert run.returncode != 0 and named, (name, run.stdout, run.stderr)
            assert not any("unexpected token" in msg for _, msg in errors), errors
            results.append({"theorem": name, "killed": True, "error": named[0][1]})
    print(json.dumps({"baseline": "pass", "theorems": len(names), "killed": len(results), "results": results}, indent=2))


if __name__ == "__main__":
    main()
