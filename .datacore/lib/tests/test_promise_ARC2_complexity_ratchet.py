"""The same guardrail judge CI runs, including behavioral bite tests."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_guardrails import copy_library, run, grow_legacy


@pytest.mark.parametrize("violation", ["new-span", "new-complexity", "legacy-growth"])
def test_complexity_judge_bites_on_new_or_growing_monolith(tmp_path, violation):
    judge = "test_complexity_ratchet.py"
    lib = copy_library(tmp_path, judge)
    clean = run(lib, judge)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    if violation == "new-span":
        (lib / "growth_probe.py").write_text("def too_large():\n" + "    pass\n" * 52)
    elif violation == "new-complexity":
        (lib / "growth_probe.py").write_text(
            "def too_complex(x):\n" + "    if x: pass\n" * 12
        )
    else:
        grow_legacy(lib)
    broken = run(lib, judge)
    assert broken.returncode != 0, "CI accepted complexity growth"
    assert "ratchet tripped" in broken.stdout
