"""Anti-monolith complexity & function-span ratchet for .datacore/lib/.

Ceilings for all new functions in non-test Python files under .datacore/lib/:
  - Span <= 50 lines (end_lineno - lineno + 1)
  - McCabe cyclomatic complexity <= 10

Legacy functions exceeding those limits are recorded in `complexity_baseline.json`.
They may shrink or disappear, never grow; any new function exceeding the ceiling fails.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parents[1]
BASELINE_PATH = Path(__file__).resolve().parent / "complexity_baseline.json"
MAX_SPAN = 50
MAX_MCCABE = 10


def _mccabe_complexity(fn: ast.AST) -> int:
    """Compute McCabe cyclomatic complexity for a single function node (excluding nested defs)."""
    score = 1
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.With, ast.AsyncWith)):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += max(len(node.values) - 1, 1)
        elif isinstance(node, ast.comprehension):
            score += 1 + len(node.ifs)
        elif hasattr(ast, "MatchCase") and isinstance(node, ast.MatchCase):
            score += 1
        stack.extend(ast.iter_child_nodes(node))
    return score


def analyze_source(source: str, rel_path: str) -> dict[str, dict[str, int]]:
    """Return { 'rel_path::qualname': {'span': int, 'mccabe': int} } for functions above ceiling."""
    tree = ast.parse(source)
    over: dict[str, dict[str, int]] = {}
    counts: dict[str, int] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                nxt = f"{prefix}.{child.name}" if prefix else child.name
                visit(child, nxt)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                base = f"{prefix}.{child.name}" if prefix else child.name
                counts[base] = counts.get(base, 0) + 1
                qual = base if counts[base] == 1 else f"{base}#{counts[base]}"
                span = (child.end_lineno or child.lineno) - child.lineno + 1
                cc = _mccabe_complexity(child)
                if span > MAX_SPAN or cc > MAX_MCCABE:
                    over[f"{rel_path}::{qual}"] = {"span": span, "mccabe": cc}
                visit(child, qual)
            else:
                visit(child, prefix)

    visit(tree, "")
    return over


def scan_library(lib_dir: Path = LIB_DIR) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for path in sorted(lib_dir.rglob("*.py")):
        rel_parts = path.relative_to(lib_dir).parts
        if "tests" in rel_parts or "__pycache__" in rel_parts or path.name.startswith("test_"):
            continue
        rel = path.relative_to(lib_dir).as_posix()
        source = path.read_text(encoding="utf-8", errors="replace")
        result.update(analyze_source(source, rel))
    return result


def check_against_baseline(
    current: dict[str, dict[str, int]],
    baseline: dict[str, dict[str, int]],
) -> list[str]:
    violations: list[str] = []
    for key, metrics in sorted(current.items()):
        allowed = baseline.get(key)
        if allowed is None:
            violations.append(
                f"NEW monolith {key}: span={metrics['span']} (max {MAX_SPAN}), mccabe={metrics['mccabe']} (max {MAX_MCCABE})"
            )
            continue
        if metrics["span"] > max(allowed["span"], MAX_SPAN):
            violations.append(f"GREW span {key}: {allowed['span']} -> {metrics['span']}")
        if metrics["mccabe"] > max(allowed["mccabe"], MAX_MCCABE):
            violations.append(f"GREW mccabe {key}: {allowed['mccabe']} -> {metrics['mccabe']}")
    return violations


def test_core_complexity_ratchet() -> None:
    assert BASELINE_PATH.is_file(), f"Missing baseline file {BASELINE_PATH}"
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    violations = check_against_baseline(scan_library(), baseline)
    assert not violations, (
        "Anti-monolith complexity ratchet tripped (keep new functions <= 50 lines and McCabe <= 10; "
        "do not grow legacy monoliths):\n" + "\n".join(violations)
    )


def test_ratchet_rejects_new_monolith_and_allows_shrinking() -> None:
    long_fn = "def too_long():\n" + "".join(f"    x = {i}\n" for i in range(55))
    over = analyze_source(long_fn, "demo.py")
    assert "demo.py::too_long" in over
    assert check_against_baseline(over, {}) != []
    assert check_against_baseline(over, {"demo.py::too_long": {"span": 60, "mccabe": 2}}) == []
    assert check_against_baseline(over, {"demo.py::too_long": {"span": 52, "mccabe": 2}}) != []


def test_ratchet_rejects_high_mccabe() -> None:
    branches = "\n".join(f"    if x == {i}: return {i}" for i in range(11))
    src = f"def branchy(x):\n{branches}\n    return -1\n"
    over = analyze_source(src, "demo.py")
    assert over["demo.py::branchy"]["mccabe"] == 12
    assert check_against_baseline(over, {}) != []


def test_ratchet_catches_function_nested_in_control_flow() -> None:
    body = "".join(f"        x = {i}\n" for i in range(55))
    src = f"if True:\n    def hidden_monolith():\n{body}"
    over = analyze_source(src, "demo.py")
    assert "demo.py::hidden_monolith" in over
    assert check_against_baseline(over, {}) != []
