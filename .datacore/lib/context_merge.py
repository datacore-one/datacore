#!/usr/bin/env python3
"""Layered Context Merge Utility (DIP-0002).

Thin CLI and compatibility facade over :mod:`context` (``context.tables``,
``context.guards``, ``context.compose``).
"""
# ruff: noqa: E402, F401

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

_LIB = str(Path(__file__).resolve().parent)
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from context import compose as _compose
from context import guards as _guards
from context import tables as _tables
from context.compose import (
    DEFAULT_EMIT,
    _EMIT_NAME,
    _registry_inputs,
    composed_drift,
    emit_targets_from_env,
    expected_context,
    find_all_contexts,
    merge_context,
    validate_layers,
)
from context.guards import (
    GENERATED_HEADER,
    LAYERS,
    NOT_PUBLIC_LEVELS,
    PRIVATE_PATTERNS,
    UNTRACKED_ONLY_LEVELS,
    VALIDATED_LAYERS,
    _GITHUB_PREFIX,
    _ensure_composed_ignored,
    _twin_would_be_tracked,
    output_untracked_refusal,
    private_context_reason,
    remote_slug,
)
from context.tables import (
    REGISTRY_MARKER,
    _format_triggers,
    _generate_agents_table,
    _generate_commands_table,
    _generate_infrastructure_table,
    _generate_modules_table,
    _generate_sources_table,
    _load_yaml,
    _parse_frontmatter,
    _truncate,
    inject_registries,
    yaml,
)

PUBLIC_REPO_DENYLIST: Optional[Path] = None


def _denylist_path() -> Path:
    return _guards._denylist_path(PUBLIC_REPO_DENYLIST)


def public_remotes(directory: Path) -> tuple[list[str] | None, str | None]:
    return _guards.public_remotes(directory, denylist=PUBLIC_REPO_DENYLIST)


def shared_layer_refusal(
    output_file: Path, existing_layers: list[Path], name: str = "CLAUDE"
) -> str | None:
    return _guards.shared_layer_refusal(
        output_file, existing_layers, name=name, denylist=PUBLIC_REPO_DENYLIST
    )


def rebuild_context(
    component_path: Path,
    name: str = "CLAUDE",
    dry_run: bool = False,
    include_markers: bool = True,
    emit: Optional[list[str]] = None,
) -> tuple[bool, list[str]]:
    return _compose.rebuild_context(
        component_path,
        name=name,
        dry_run=dry_run,
        include_markers=include_markers,
        emit=emit,
        untracked_fn=output_untracked_refusal,
        shared_fn=shared_layer_refusal,
    )


def rebuild_all(
    root_path: Path, dry_run: bool = False, emit: Optional[list[str]] = None
) -> tuple[int, int, list[str]]:
    return _compose.rebuild_all(
        root_path, dry_run=dry_run, emit=emit, rebuild_fn=rebuild_context
    )


def check_installation(root_path: Path, fix: bool = False) -> list[str]:
    return _compose.check_installation(root_path, fix=fix, rebuild_fn=rebuild_context)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Merge layered context files (DIP-0002)")
    sub = parser.add_subparsers(dest="command", help="Commands")

    rb = sub.add_parser("rebuild", help="Rebuild composed context files")
    rb.add_argument("--path", type=Path, default=Path("."), help="Path to component or root for --all")
    rb.add_argument("--name", default="CLAUDE", help="Base name of context file (default: CLAUDE)")
    rb.add_argument("--all", action="store_true", help="Rebuild all context files under path")
    rb.add_argument("--dry-run", action="store_true", help="Show what would be done without writing")
    rb.add_argument("--no-markers", action="store_true", help="Don't include layer boundary markers")
    rb.add_argument(
        "--emit", nargs="?", const=",".join(DEFAULT_EMIT), default=None,
        help="Extra context names (comma list; bare --emit means AGENTS,GEMINI; else $DATACORE_CONTEXT_EMIT)",
    )

    val = sub.add_parser("validate", help="Validate layers for private content and composed drift")
    val.add_argument("--path", type=Path, default=Path("."), help="Path to component directory")
    val.add_argument("--name", default="CLAUDE", help="Base name of context file (default: CLAUDE)")

    chk = sub.add_parser("check", help="Check root and space CLAUDE.md files against layers")
    chk.add_argument("--path", type=Path, default=Path(__file__).resolve().parents[2], help="Datacore root")
    chk.add_argument("--fix", action="store_true", help="rebuild stale composed files")
    chk.add_argument("--quiet", action="store_true", help="print nothing when all match")

    tr = sub.add_parser("trace", help="Show which layer contains a section")
    tr.add_argument("section", help="Section header to find")
    tr.add_argument("--path", type=Path, default=Path("."), help="Path to component directory")
    tr.add_argument("--name", default="CLAUDE", help="Base name of context file (default: CLAUDE)")
    return parser


def _cmd_rebuild(args: argparse.Namespace) -> int:
    emit = (
        [n.strip() for n in args.emit.split(",") if _EMIT_NAME.match(n.strip())]
        if args.emit else emit_targets_from_env()
    )
    if args.all:
        success, failure, warnings = rebuild_all(args.path, dry_run=args.dry_run, emit=emit)
        print(f"\nRebuilt: {success} OK, {failure} with warnings")
        ok = failure == 0
    else:
        ok, warnings = rebuild_context(
            args.path, args.name, dry_run=args.dry_run,
            include_markers=not args.no_markers,
            emit=emit if args.name == "CLAUDE" else None,
        )
    for w in warnings:
        print(f"  {w}", file=sys.stderr)
    return 0 if ok else 1


def _cmd_validate(args: argparse.Namespace) -> int:
    warnings = validate_layers(args.path, args.name)
    drift = composed_drift(args.path, args.name)
    if drift:
        warnings.append(f"ERROR: {drift}")
    if warnings:
        print("Validation failed:")
        for w in warnings:
            print(f"  {w}")
        return 1
    print("Validation passed")
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    problems = check_installation(args.path, fix=args.fix)
    for p in problems:
        print(f"Context check: {p}")
    if not problems and not args.quiet:
        print("Context check passed: every composed CLAUDE.md matches its layers")
    return 1 if problems and not args.quiet else 0


def _cmd_trace(args: argparse.Namespace) -> int:
    component_path = Path(args.path)
    found_in = []
    for suffix, level in LAYERS:
        layer_file = component_path / f"{args.name}.{suffix}.md"
        if layer_file.exists() and args.section.lower() in layer_file.read_text().lower():
            found_in.append(f"{suffix} ({level})")
    if found_in:
        print(f"'{args.section}' found in: {', '.join(found_in)}")
    else:
        print(f"'{args.section}' not found in any layer")
    return 0


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    handlers = {
        "rebuild": _cmd_rebuild,
        "validate": _cmd_validate,
        "check": _cmd_check,
        "trace": _cmd_trace,
    }
    handler = handlers.get(args.command)
    if handler is None:
        parser.print_help()
        return
    sys.exit(handler(args))


if __name__ == "__main__":
    main()
