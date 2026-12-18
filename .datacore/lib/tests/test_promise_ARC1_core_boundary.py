"""The same guardrail judge CI runs, including behavioral bite tests."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_guardrails import copy_library, run


@pytest.mark.parametrize("violation", ["import", "domain-file"])
def test_boundary_judge_accepts_core_and_rejects_a_module_leak(tmp_path, violation):
    judge = "test_core_boundaries.py"
    lib = copy_library(tmp_path, judge)
    clean = run(lib, judge)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    if violation == "import":
        (lib / "boundary_probe.py").write_text("import modules.crm.contacts\n")
    else:
        (lib / "whatsapp_probe.py").write_text("VALUE=1\n")
    broken = run(lib, judge)
    assert broken.returncode != 0, "CI accepted a core/module boundary violation"
    assert (
        "must not import" in broken.stdout or "belong in their module" in broken.stdout
    )
