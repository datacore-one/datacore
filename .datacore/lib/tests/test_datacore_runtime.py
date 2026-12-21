"""Tests for datacore.runtime optional module loading and OpenClaw gateway prompt."""
from __future__ import annotations

import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from datacore import runtime  # noqa: E402
from executors import openclaw as oc  # noqa: E402


def test_load_optional_module_skips_empty_pycache_namespace_shadow(tmp_path, monkeypatch):
    """A leftover __pycache__-only dir in core lib must not shadow a moved module package."""
    shadow_root = tmp_path / "core_lib"
    (shadow_root / "shadow_pkg" / "__pycache__").mkdir(parents=True)

    mod_lib = tmp_path / ".datacore" / "modules" / "demo" / "lib" / "shadow_pkg"
    mod_lib.mkdir(parents=True)
    (mod_lib / "__init__.py").write_text("VALUE = 'from_module'\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(shadow_root))
    sys.modules.pop("shadow_pkg", None)
    try:
        loaded = runtime.load_optional_module("shadow_pkg", owner_module="demo", root=tmp_path)
        assert loaded is not None
        assert getattr(loaded, "VALUE", None) == "from_module"
        assert loaded.__file__ is not None
    finally:
        sys.modules.pop("shadow_pkg", None)


def test_load_optional_module_prepends_even_when_lib_dir_already_after_shadow(tmp_path, monkeypatch):
    """If module lib is already on sys.path AFTER the shadow dir, prepend still wins (including dotted names)."""
    shadow_root = tmp_path / "core_lib"
    (shadow_root / "dotted_pkg" / "__pycache__").mkdir(parents=True)

    mod_lib_root = tmp_path / ".datacore" / "modules" / "demo" / "lib"
    pkg = mod_lib_root / "dotted_pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "sub.py").write_text("TAG = 'ok'\n", encoding="utf-8")

    # Place shadow_root BEFORE mod_lib_root on sys.path
    monkeypatch.setattr(sys, "path", [str(shadow_root), str(mod_lib_root), *sys.path])
    for name in ("dotted_pkg.sub", "dotted_pkg"):
        sys.modules.pop(name, None)
    try:
        loaded = runtime.load_optional_module("dotted_pkg.sub", owner_module="demo", root=tmp_path)
        assert loaded is not None
        assert getattr(loaded, "TAG", None) == "ok"
        assert sys.path[0] == str(shadow_root)  # restored cleanly
    finally:
        for name in ("dotted_pkg.sub", "dotted_pkg"):
            sys.modules.pop(name, None)


def test_openclaw_gateway_prompt_requires_absolute_paths_under_workspace(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        msg_path = cmd[cmd.index("--message-file") + 1]
        seen["message"] = Path(msg_path).read_text(encoding="utf-8")

        class _Res:
            returncode = 0
            stdout = '{"status": "ok", "result": {"payloads": [{"text": "done"}]}}'
            stderr = ""

        return _Res()

    monkeypatch.setattr(oc.shutil, "which", lambda name: "/usr/bin/openclaw")
    monkeypatch.setattr(oc, "_run_openclaw", fake_run)
    ex = oc.OpenClawGatewayExecutor()
    ex._cwd = str(tmp_path)
    monkeypatch.setattr(ex, "_execution_env", lambda: {})
    text, _ = ex._invoke("Write token into 4-archive/out.txt", timeout_s=30)
    assert text == "done"
    assert str(tmp_path.resolve()) in seen["message"]
    assert "full absolute path" in seen["message"]
