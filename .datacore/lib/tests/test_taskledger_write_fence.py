"""No test, and no process a test starts, writes into a real space (48 false "telegram.sent" records on 2026-12-06)."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LIB))
import taskledger as L  # noqa: E402


def test_a_fenced_root_refuses_the_ledger_and_the_log(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_LEDGER_WRITE_FENCE", os.pathsep.join(["/nowhere", str(tmp_path / "real")]))
    space = tmp_path / "real" / "1-space"
    with pytest.raises(PermissionError, match="fenced"):
        L.Ledger(space, "t@test").add("x")
    with pytest.raises(PermissionError, match="fenced"):
        L.Log(space, "t@test").write("metric.attest", {})
    assert not space.exists()
    L.Ledger(tmp_path / "scratch", "t@test").add("x")


def test_the_suite_fences_the_installation_for_child_processes():
    for root in (LIB.parents[1], Path.home() / "Data"):
        code = (f"import sys; sys.path.insert(0, {str(LIB)!r}); import taskledger as L; "
                f"L._fenced({str(root / '0-no-such-space')!r})")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert r.returncode and "PermissionError" in r.stderr, r.stderr
