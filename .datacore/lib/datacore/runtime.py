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
def _scoped_path(directory: Path, *, prepend: bool = False) -> Iterator[None]:
    """Expose `directory` on `sys.path` only for the duration of an import."""
    entry = str(directory)
    added = entry not in sys.path
    if added:
        if prepend:
            sys.path.insert(0, entry)
        else:
            sys.path.append(entry)
    try:
        yield
    finally:
        if added and entry in sys.path:
            sys.path.remove(entry)


def _is_empty_namespace(mod: ModuleType) -> bool:
    """True for a PEP 420 namespace package (e.g. a leftover __pycache__-only dir)."""
    return getattr(mod, "__file__", None) is None and getattr(mod, "__path__", None) is not None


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
    mod: ModuleType | None = None
    try:
        mod = importlib.import_module(module_name)
    except ImportError:
        mod = None
    if mod is not None and (not owner_module or not _is_empty_namespace(mod)):
        return mod
    if not owner_module:
        return None
    lib_dir = module_lib_dir(owner_module, root=root)
    if lib_dir is None:
        return mod
    if mod is not None:
        sys.modules.pop(module_name, None)
    with _scoped_path(lib_dir, prepend=True):
        try:
            loaded = importlib.import_module(module_name)
            return loaded if not _is_empty_namespace(loaded) else mod
        except ImportError:
            return mod
