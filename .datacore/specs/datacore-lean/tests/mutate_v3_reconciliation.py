"""Mutation evidence for every explicit theorem added in the v3 reconciliation.

Run with Python from any directory. Changes only TemporaryDirectory copies.
Rejects baseline errors, missing edits and failures outside the named theorem.
"""
import json
import re
import subprocess
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
CASES = [
    ("Credentials", "v3_cache_rejects_future", "0 ≤ now - t ∧ now - t < ttl", "True ∧ now - t < ttl"),
    ("Credentials", "v3_cache_rejects_expired", "0 ≤ now - t ∧ now - t < ttl", "0 ≤ now - t ∧ True"),
    ("Credentials", "v3_cache_binds_value", "∨ !binding then", "∨ false then"),
    ("Credentials", "v3_strict_uncached_refuses", "| .fail => ⟨false, 1, .dead⟩", "| .fail => ⟨true, 0, .silent⟩"),
    ("Credentials", "v3_cache_can_serve_without_fresh_probe", "if noVerify || cacheHit then", "if noVerify then"),
    ("Guards", "all_checks_required", "| .deny :: _ => false", "| .deny :: _ => true"),
    ("Guards", "exception_refuses", "| .error :: _ => false", "| .error :: _ => true"),
    ("Guards", "denial_refuses", "| .deny :: _ => false", "| .deny :: _ => true"),
    ("Guards", "all_pass_reachable", "| .pass :: rest => allows rest", "| .pass :: rest => false"),
    ("Knowledge", "v3_each_selected_output_safe", "((!hasPrivate present || allowed g) &&", "(true &&"),
    ("Knowledge", "v3_refuses_unsafe_twin", "((!hasPrivate present || allowed g) &&", "(true &&"),
    ("Knowledge", "v3_safe_twins_reachable", "| [] => true\n  | (g, v) :: rest =>", "| [] => false\n  | (g, v) :: rest =>"),
]


def lean(path):
    return subprocess.run(["lake", "env", "lean", str(path)], cwd=PROJECT,
                          capture_output=True, text=True, timeout=90)


def main():
    results = []
    for model in sorted({c[0] for c in CASES}):
        path = PROJECT / "DatacoreSpec" / f"{model}.lean"
        checked = lean(path)
        if checked.returncode:
            raise SystemExit(f"Baseline {model} failed: {checked.stdout}{checked.stderr}")
    with tempfile.TemporaryDirectory(prefix="dc-v3-reconciliation-") as temp:
        for model, theorem, old, new in CASES:
            source = (PROJECT / "DatacoreSpec" / f"{model}.lean").read_text()
            assert source.count(old) == 1, (model, theorem, source.count(old))
            mutated = source.replace(old, new)
            start = re.search(r"^theorem " + re.escape(theorem) + r"\b", mutated, re.M)
            assert start, theorem
            tail = re.search(r"^\s*(?:theorem |end )", mutated[start.end():], re.M)
            low = mutated[:start.start()].count("\n") + 1
            high = mutated[:start.end() + tail.start()].count("\n") + 1 if tail else len(mutated.splitlines())
            path = Path(temp) / f"{model}.lean"
            path.write_text(mutated)
            result = lean(path)
            output = result.stdout + result.stderr
            lines = [int(x) for x in re.findall(r"\.lean:(\d+):\d+: error:", output)]
            killed = result.returncode != 0 and any(low <= n < high for n in lines)
            diagnostics = [line for line in output.splitlines() if ": error:" in line]
            results.append({"model": model, "theorem": theorem, "baseline_pass": True,
                            "mutation": f"{old} -> {new}", "mutation_fail": killed,
                            "diagnostics": diagnostics})
    print(json.dumps(results, indent=2))
    return 0 if all(r["mutation_fail"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
