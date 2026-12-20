"""Package-first runtime loader for optional Datacore module helpers.

Installed packages import directly via standard Python packaging (`datacore-core`
and installed module distributions) with zero `sys.path` mutation. When running
directly from a source checkout, `load_optional_module` falls back to loading
from `.datacore/modules/<owner>/lib` in one explicit, auditable place instead of
scattering `sys.path.insert` hacks across core libraries.
"""
from __future__ import annotations

import importlib
import sys
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Iterator

CORE_LIB = Path(__file__).resolve().parent.parent
MODULES_DIR = CORE_LIB.parent / "modules"


@contextmanager
def _scoped_path(directory: Path) -> Iterator[None]:
    """Expose `directory` on `sys.path` only for the duration of an import."""
    entry = str(directory)
    added = entry not in sys.path
    if added:
        sys.path.append(entry)
    try:
        yield
    finally:
        if added and entry in sys.path:
            sys.path.remove(entry)


def module_lib_dir(owner_module: str, *, root: Path | None = None) -> Path | None:
    """Return `.datacore/modules/<owner_module>/lib` if present on disk."""
    base = (root / ".datacore" / "modules") if root is not None else MODULES_DIR
    candidate = base / owner_module / "lib"
    return candidate if candidate.is_dir() else None


def load_optional_module(
    module_name: str,
    *,
    owner_module: str | None = None,
    root: Path | None = None,
) -> ModuleType | None:
    """Import an optional helper via installed packages first, then module checkout."""
    try:
        return importlib.import_module(module_name)
    except ImportError:
        pass
    if not owner_module:
        return None
    lib_dir = module_lib_dir(owner_module, root=root)
    if lib_dir is None:
        return None
    with _scoped_path(lib_dir):
        try:
            return importlib.import_module(module_name)
        except ImportError:
            return None
