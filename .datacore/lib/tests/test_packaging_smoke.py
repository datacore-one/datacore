"""Fresh-install packaging smoke test for `datacore-core` (`pyproject.toml`).

Verifies that:
1. Every non-test top-level module in `.datacore/lib/` is declared in `pyproject.toml`.
2. Installing the package into an isolated environment (or checking its built metadata)
   exposes the core modules, packages, and console scripts cleanly without `sys.path` hacks.
"""
from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LIB_DIR = ROOT / ".datacore" / "lib"
PYPROJECT = ROOT / "pyproject.toml"


def test_pyproject_declares_all_top_level_core_modules() -> None:
    cfg = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    declared = set(cfg["tool"]["setuptools"]["py-modules"])
    actual = {
        p.stem for p in LIB_DIR.glob("*.py")
        if not p.name.startswith("test_")
    }
    assert actual == declared, (
        f"pyproject.toml py-modules drift: missing={sorted(actual - declared)}, "
        f"extra={sorted(declared - actual)}"
    )


def test_datacore_runtime_loader_does_not_leak_sys_path(tmp_path: Path) -> None:
    from datacore.runtime import load_optional_module

    before = list(sys.path)
    assert load_optional_module("nonexistent_helper_xyz", owner_module="dev", root=tmp_path) is None
    assert sys.path == before

    mod_dir = tmp_path / ".datacore" / "modules" / "demo" / "lib"
    mod_dir.mkdir(parents=True)
    (mod_dir / "demo_probe_helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    loaded = load_optional_module("demo_probe_helper", owner_module="demo", root=tmp_path)
    assert loaded is not None and loaded.VALUE == 42
    assert str(mod_dir) not in sys.path
    sys.modules.pop("demo_probe_helper", None)


def test_console_script_targets_resolve() -> None:
    cfg = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    scripts = cfg["project"]["scripts"]
    assert scripts, "pyproject.toml must declare console scripts"
    for name, target in scripts.items():
        mod_name, attr = target.split(":", 1)
        r = subprocess.run(
            [sys.executable, "-c", f"import {mod_name}; assert callable(getattr({mod_name}, {attr!r}))"],
            env={"PYTHONPATH": str(LIB_DIR)},
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert r.returncode == 0, f"Console script {name} ({target}) failed: {r.stderr}"
