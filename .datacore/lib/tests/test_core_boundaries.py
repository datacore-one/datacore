"""Structural core-vs-module boundary guard for .datacore/lib/.

Core libraries must stay domain-agnostic:
1. Core Python modules in .datacore/lib/ must never import from Datacore modules.
2. Domain-specific scripts (CRM, Readwise, WhatsApp, image generation, marketplace)
   belong in their owning module, not in .datacore/lib/.
"""
from __future__ import annotations

import ast
from pathlib import Path

LIB_DIR = Path(__file__).resolve().parents[1]

FORBIDDEN_IMPORT_PREFIXES = (
    "modules",
    "datacore.modules",
    "datacortex",
)

# Grandfathered optional bridge until hooks.py is rebuilt in Phase 4 (ratchet: shrink only).
LEGACY_ALLOWED_IMPORTS = frozenset({
    ("hooks.py", "datacortex.ai.embeddings"),
})

FORBIDDEN_CORE_PREFIXES = (
    "telegram_crm",
    "telegram_full_crm",
    "readwise_",
    "whatsapp_",
    "midjourney_",
    "etsy_",
)


def iter_core_python_files(lib_dir: Path = LIB_DIR) -> list[Path]:
    out: list[Path] = []
    for path in sorted(lib_dir.rglob("*.py")):
        rel_parts = path.relative_to(lib_dir).parts
        if "tests" in rel_parts or "__pycache__" in rel_parts:
            continue
        if path.name.startswith("test_"):
            continue
        out.append(path)
    return out


def find_forbidden_imports(source: str) -> list[tuple[int, str]]:
    tree = ast.parse(source)
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_import(alias.name):
                    hits.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if _is_forbidden_import(node.module):
                hits.append((node.lineno, node.module))
    return hits


def _is_forbidden_import(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in FORBIDDEN_IMPORT_PREFIXES)


def find_forbidden_filenames(lib_dir: Path = LIB_DIR) -> list[str]:
    bad: list[str] = []
    for path in iter_core_python_files(lib_dir):
        if any(path.name.startswith(prefix) for prefix in FORBIDDEN_CORE_PREFIXES):
            bad.append(path.relative_to(lib_dir).as_posix())
    return bad


def test_core_lib_never_imports_modules() -> None:
    violations: list[str] = []
    for path in iter_core_python_files():
        rel = path.relative_to(LIB_DIR).as_posix()
        source = path.read_text(encoding="utf-8", errors="replace")
        for lineno, mod in find_forbidden_imports(source):
            if (rel, mod) in LEGACY_ALLOWED_IMPORTS:
                continue
            violations.append(f"{rel}:{lineno} imports {mod}")
    assert not violations, "Core .datacore/lib must not import modules:\n" + "\n".join(violations)


def test_no_domain_leaked_filenames_in_core() -> None:
    bad = find_forbidden_filenames()
    assert not bad, "Domain-specific scripts belong in their module, not .datacore/lib/:\n" + "\n".join(bad)


def test_no_cross_module_sys_path_hacks_in_core() -> None:
    """Only datacore/runtime.py may resolve optional sibling module lib paths."""
    offenders: list[str] = []
    for path in iter_core_python_files():
        rel = path.relative_to(LIB_DIR).as_posix()
        if rel == "datacore/runtime.py":
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(source.splitlines(), 1):
            if "sys.path" in line and "modules" in line:
                offenders.append(f"{rel}:{lineno}: {line.strip()}")
    assert not offenders, (
        "Core modules must use datacore.runtime.load_optional_module instead of "
        "mutating sys.path to reach sibling modules:\n" + "\n".join(offenders)
    )


def test_detector_catches_forbidden_import() -> None:
    hits = find_forbidden_imports(
        "import modules.crm.lib.contacts\n"
        "from datacortex.core import db\n"
        "import datacortex_utils\n"
        "from .modules import local_helper\n"
    )
    assert [m for _, m in hits] == ["modules.crm.lib.contacts", "datacortex.core"]


def test_detector_catches_forbidden_filename(tmp_path: Path) -> None:
    (tmp_path / "readwise_sync.py").write_text("x = 1\n", encoding="utf-8")
    assert find_forbidden_filenames(tmp_path) == ["readwise_sync.py"]
