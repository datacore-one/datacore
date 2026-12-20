"""Core composition, rebuild, validation, and drift detection for layered contexts."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable, Optional

from context.guards import (
    GENERATED_HEADER,
    LAYERS,
    PRIVATE_PATTERNS,
    UNTRACKED_ONLY_LEVELS,
    VALIDATED_LAYERS,
    _ensure_composed_ignored,
    _twin_would_be_tracked,
    output_untracked_refusal,
    shared_layer_refusal,
)
from context.tables import REGISTRY_MARKER, inject_registries

DEFAULT_EMIT = ("AGENTS", "GEMINI")
_EMIT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


def emit_targets_from_env() -> list[str]:
    """Extra context filenames requested via DATACORE_CONTEXT_EMIT (comma list)."""
    raw = os.environ.get("DATACORE_CONTEXT_EMIT", "")
    return [n.strip() for n in raw.split(",") if _EMIT_NAME.match(n.strip())]


def _scan_private_patterns(layer_file: Path, layer_content: str) -> list[str]:
    warnings: list[str] = []
    for pattern, description in PRIVATE_PATTERNS:
        matches = re.findall(pattern, layer_content)
        if matches:
            suffix = "..." if len(matches) > 3 else ""
            warnings.append(
                f"WARNING: {layer_file.name} contains potential {description}: {matches[:3]}{suffix}"
            )
    return warnings


def merge_context(
    component_path: Path,
    name: str = "CLAUDE",
    include_markers: bool = True,
    validate: bool = True,
) -> tuple[str, list[str]]:
    """Merge layered context files into single output."""
    component_path = Path(component_path)
    parts: list[str] = []
    warnings: list[str] = []
    if include_markers:
        parts.extend([
            f"{GENERATED_HEADER}\n",
            f"<!-- Source: {name}.base.md + .space.md + .local.md -->\n",
            "<!-- Regenerate: datacore context rebuild -->\n\n",
        ])
    for suffix, level in LAYERS:
        layer_file = component_path / f"{name}.{suffix}.md"
        if not layer_file.exists():
            continue
        layer_content = layer_file.read_text()
        if validate and level in VALIDATED_LAYERS:
            warnings.extend(_scan_private_patterns(layer_file, layer_content))
        if include_markers:
            parts.append(f"<!-- === Layer: {suffix.upper()} ({level}) === -->\n\n")
        parts.append(layer_content.strip())
        parts.append("\n\n")
    return "".join(parts).strip() + "\n", warnings


def _select_emit_outputs(
    component_path: Path,
    name: str,
    output_file: Path,
    emit: Optional[list[str]],
) -> tuple[list[Path], list[str]]:
    outputs = [output_file]
    notices: list[str] = []
    previous = output_file.read_text() if output_file.exists() else None
    for extra in emit or []:
        if extra == name:
            continue
        twin = component_path / f"{extra}.md"
        if twin.exists():
            existing = twin.read_text()
            if GENERATED_HEADER not in existing and existing != previous:
                notices.append(f"not overwriting {twin}: it was not written by context_merge")
                continue
        tracked_reason = _twin_would_be_tracked(twin)
        if tracked_reason:
            notices.append(f"not writing {twin}: {tracked_reason}")
            continue
        outputs.append(twin)
    return outputs, notices


def _check_output_refusals(
    outputs: list[Path],
    existing_layers: list[Path],
    name: str,
    untracked_fn: Callable[[Path], str | None],
    shared_fn: Callable[[Path, list[Path], str], str | None],
) -> str | None:
    levels = dict(LAYERS)
    has_private = any(
        levels.get(f.name[len(name) + 1:-len(".md")]) in UNTRACKED_ONLY_LEVELS
        for f in existing_layers
    )
    for out in outputs:
        if has_private:
            refusal = untracked_fn(out)
            if refusal:
                return refusal
        refusal = shared_fn(out, existing_layers, name)
        if refusal:
            return refusal
    return None


def _render_with_registries(
    component_path: Path, name: str, include_markers: bool
) -> tuple[str, list[str]]:
    merged_content, warnings = merge_context(component_path, name, include_markers=include_markers)
    datacore_dir = component_path / ".datacore"
    if datacore_dir.is_dir() and REGISTRY_MARKER.search(merged_content):
        merged_content = inject_registries(merged_content, datacore_dir)
    return merged_content, warnings


def rebuild_context(
    component_path: Path,
    name: str = "CLAUDE",
    dry_run: bool = False,
    include_markers: bool = True,
    emit: Optional[list[str]] = None,
    *,
    untracked_fn: Optional[Callable[[Path], str | None]] = None,
    shared_fn: Optional[Callable[[Path, list[Path], str], str | None]] = None,
) -> tuple[bool, list[str]]:
    """Rebuild a composed context file (and optional harness twins) from its layers."""
    component_path = Path(component_path)
    output_file = component_path / f"{name}.md"
    existing_layers = [
        p for suffix, _ in LAYERS if (p := component_path / f"{name}.{suffix}.md").exists()
    ]
    if not existing_layers:
        return False, [f"No layer files found for {name} in {component_path}"]

    merged_content, warnings = _render_with_registries(component_path, name, include_markers)
    if dry_run:
        preview = merged_content[:500] + "..." if len(merged_content) > 500 else merged_content
        print(f"Would write to {output_file}:\n" + "-" * 40 + "\n" + preview)
        return len(warnings) == 0, warnings

    outputs, notices = _select_emit_outputs(component_path, name, output_file, emit)
    refusal = _check_output_refusals(
        outputs, existing_layers, name,
        untracked_fn or output_untracked_refusal,
        shared_fn or shared_layer_refusal,
    )
    if refusal:
        return False, warnings + [refusal]

    for out in outputs:
        out.write_text(merged_content)
    _ensure_composed_ignored(output_file)
    return len(warnings) == 0, warnings + notices


def validate_layers(component_path: Path, name: str = "CLAUDE") -> list[str]:
    """Validate that PUBLIC layer doesn't contain private content."""
    _, warnings = merge_context(Path(component_path), name, include_markers=False, validate=True)
    return warnings


def expected_context(component_path: Path, name: str = "CLAUDE") -> str:
    """What ``rebuild`` would write for this component right now (nothing written)."""
    component_path = Path(component_path)
    merged, _ = merge_context(component_path, name)
    datacore_dir = component_path / ".datacore"
    if datacore_dir.is_dir() and REGISTRY_MARKER.search(merged):
        merged = inject_registries(merged, datacore_dir)
    return merged


def _registry_inputs(component_path: Path, name: str = "CLAUDE") -> list[Path]:
    """Files ``inject_registries`` reads for this component, when its layers use markers."""
    datacore_dir = Path(component_path) / ".datacore"
    if not datacore_dir.is_dir():
        return []
    merged, _ = merge_context(component_path, name, include_markers=False, validate=False)
    if not REGISTRY_MARKER.search(merged):
        return []
    reg = datacore_dir / "registry"
    files = [
        reg / f
        for f in (
            "agents.yaml", "agents.local.yaml", "commands.yaml",
            "commands.local.yaml", "sources.yaml", "infrastructure.yaml",
        )
    ]
    files += list((datacore_dir / "modules").glob("*/module.yaml"))
    return [p for p in files if p.exists()]


def composed_drift(component_path: Path, name: str = "CLAUDE") -> Optional[str]:
    """Why the composed file differs from its layers, or None when it matches (SPC-4)."""
    component_path = Path(component_path)
    layers = [p for suffix, _ in LAYERS if (p := component_path / f"{name}.{suffix}.md").exists()]
    if not layers:
        return None
    out = component_path / f"{name}.md"
    if not out.exists():
        return f"{out} is missing: run `context_merge.py rebuild --path {component_path}`"
    if out.read_text() == expected_context(component_path, name):
        return None
    inputs = layers + _registry_inputs(component_path, name)
    newest = max(p.stat().st_mtime for p in inputs)
    if newest > out.stat().st_mtime or GENERATED_HEADER not in out.read_text()[:200]:
        return (
            f"{out} is stale: its layers changed since the last rebuild "
            f"(run `context_merge.py rebuild --path {component_path}`)"
        )
    return (
        f"{out} was hand-edited: it differs from its layers; move the edit into a "
        f"layer ({name}.space.md or {name}.local.md), then rebuild"
    )


def _maybe_fix_drift(d: Path, drift: Optional[str], fix: bool, rebuild_fn: Callable) -> Optional[str]:
    if not (drift and fix and (" is stale" in drift or " is missing" in drift)):
        return drift
    _, msgs = rebuild_fn(d, "CLAUDE", emit=emit_targets_from_env())
    if composed_drift(d) is None:
        return None
    return f"{drift} -- rebuild did not fix it: {'; '.join(msgs[-1:])}"


def check_installation(root_path: Path, fix: bool = False, *, rebuild_fn: Optional[Callable] = None) -> list[str]:
    """Drift of the root's and every space's composed CLAUDE.md (SPC-4)."""
    root_path = Path(root_path)
    dirs = [root_path, *sorted(p for p in root_path.glob("[0-9]*-*") if p.is_dir())]
    fn = rebuild_fn or rebuild_context
    problems: list[str] = []
    for d in dirs:
        drift = _maybe_fix_drift(d, composed_drift(d), fix, fn)
        if drift:
            problems.append(drift)
    return problems


def find_all_contexts(root_path: Path) -> list[tuple[Path, str]]:
    """Find all context files that need rebuilding as (directory, base_name) tuples."""
    root_path = Path(root_path)
    return [(base_file.parent, base_file.stem.replace(".base", "")) for base_file in root_path.rglob("*.base.md")]


def rebuild_all(
    root_path: Path,
    dry_run: bool = False,
    emit: Optional[list[str]] = None,
    *,
    rebuild_fn: Optional[Callable] = None,
) -> tuple[int, int, list[str]]:
    """Rebuild all context files under a root path."""
    fn = rebuild_fn or rebuild_context
    success_count = 0
    failure_count = 0
    all_warnings: list[str] = []
    for component_path, name in find_all_contexts(root_path):
        ok, warnings = fn(
            component_path, name, dry_run=dry_run, emit=emit if name == "CLAUDE" else None
        )
        if ok:
            success_count += 1
            print(f"OK: {component_path / name}.md")
        else:
            failure_count += 1
            print(f"WARN: {component_path / name}.md")
        all_warnings.extend(warnings)
    return success_count, failure_count, all_warnings
