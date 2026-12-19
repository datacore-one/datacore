"""Lossless Org view hand-edit reconciliation for switched task-ledger spaces (TSK-11)."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

_HEADING_RE = re.compile(r"^(\*+) ")
_ID_RE = re.compile(r"^\s*:ID:\s*(\S+)\s*$")
_FIELDS = ("title", "state", "priority", "tags", "scheduled", "deadline", "body", "parent")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _scan_own_block(lines: list[str], start: int) -> tuple[int, str | None]:
    """Return `(own_end, drawer_id)` stopping at the next heading of any level."""
    j, in_drawer, tid = start + 1, False, None
    while j < len(lines) and not _HEADING_RE.match(lines[j]):
        stripped = lines[j].strip()
        if stripped == ":PROPERTIES:":
            in_drawer = True
        elif stripped == ":END:":
            in_drawer = False
        elif in_drawer and tid is None:
            id_m = _ID_RE.match(lines[j])
            if id_m:
                tid = id_m.group(1)
        j += 1
    return j, tid


def _heading_blocks(text: str) -> list[tuple[int, int, str | None]]:
    """Return `(start, own_end, own_id)` line spans for every heading (top-level and nested)."""
    lines = text.splitlines()
    blocks: list[tuple[int, int, str | None]] = []
    i = 0
    while i < len(lines):
        if not _HEADING_RE.match(lines[i]):
            i += 1
            continue
        own_end, tid = _scan_own_block(lines, i)
        blocks.append((i, own_end, tid))
        i = own_end
    return blocks


def hold_view_edit(space: Path, tid: str, change: str, body_text: str) -> bool:
    """Append ONE [NEEDS_REVIEW] inbox entry for an unclear/conflicting view edit (idempotent)."""
    inbox = Path(space) / "org" / "inbox.org"
    existing = inbox.read_text(encoding="utf-8") if inbox.exists() else "#+TITLE: Inbox\n"
    digest = hashlib.sha256(f"{tid}\n{change}\n{body_text.strip()}".encode("utf-8")).hexdigest()[:12]
    if f":VIEW_DIGEST: {digest}" in existing:
        return False
    snippet = "\n".join(f"  {ln}" for ln in body_text.strip().splitlines()) if body_text.strip() else "  (no text)"
    entry = (
        f"\n* TODO [NEEDS_REVIEW] View edit ({change}) on task {tid}\n"
        f"  :PROPERTIES:\n"
        f"  :VIEW_EDIT_OF: {tid}\n"
        f"  :VIEW_CHANGE: {change}\n"
        f"  :VIEW_FILE: org/next_actions.org\n"
        f"  :VIEW_DIGEST: {digest}\n"
        f"  :END:\n"
        f"{snippet}\n"
    )
    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    _atomic_write_text(inbox, existing + sep + entry)
    return True


def strip_duplicate_ids(space: Path, edited: str) -> str:
    """Keep the first occurrence of each :ID:, strip copies, and hold each copy in inbox.org."""
    lines = edited.splitlines()
    seen: set[str] = set()
    remove_ranges: list[tuple[int, int]] = []
    for start, end, tid in _heading_blocks(edited):
        if not tid:
            continue
        if tid in seen:
            remove_ranges.append((start, end))
            hold_view_edit(space, tid, "duplicate-id", "\n".join(lines[start:end]))
        else:
            seen.add(tid)
    if not remove_ranges:
        return edited
    drop = {idx for s, e in remove_ranges for idx in range(s, e)}
    kept = [ln for idx, ln in enumerate(lines) if idx not in drop]
    return "\n".join(kept) + ("\n" if edited.endswith("\n") else "")


def heading_order(text: str) -> list[str]:
    return [tid for _, _, tid in _heading_blocks(text) if tid]


def _hold_removed(space: Path, before_order: list[str], before: dict, after: dict) -> None:
    for tid in before_order:
        if tid not in after and tid in before:
            hold_view_edit(space, tid, "removed", f"Removed heading: {before[tid].get('title') or tid}")


def reconcile_removed_and_reordered(
    space: Path, before_order: list[str], after_order: list[str], before: dict, after: dict
) -> None:
    """Hold removed headings and manual heading reorders once in inbox.org."""
    _hold_removed(space, before_order, before, after)
    common_before = [tid for tid in before_order if tid in after]
    common_after = [tid for tid in after_order if tid in before]
    if common_before != common_after and common_after:
        moved = next((a for a, b in zip(common_after, common_before) if a != b), common_after[0])
        hold_view_edit(space, moved, "reorder", f"Manual reorder in view: {moved}")


def _norm_tags(val):
    items = val.strip(":").replace(",", ":").split(":") if isinstance(val, str) else (val or [])
    return sorted(x for x in items if x) or None


def _norm_current_field(current: dict, field: str, base_val=None):
    val = current.get(field)
    if field == "tags":
        return _norm_tags(val)
    if field in ("scheduled", "deadline") and isinstance(val, str):
        return val[:10] if isinstance(base_val, str) and len(base_val) == 10 else val
    if field == "body" and isinstance(val, str):
        return val.strip() or None
    return val or None


def split_field_changes(
    space: Path, tid: str, b: dict, a: dict, current: dict, *, dry_run: bool = False
) -> dict:
    """Compute non-conflicting field updates; hold 3-way clashes in inbox.org instead of clobbering."""
    change: dict = {}
    for k in _FIELDS:
        if a[k] == b[k]:
            continue
        cur_val = _norm_current_field(current, k, b[k])
        if cur_val != b[k] and cur_val != a[k]:
            if not dry_run:
                hold_view_edit(space, tid, f"conflict:{k}", f"Human {k}: {a[k]}\nLedger {k}: {cur_val}")
            continue
        change[k] = a[k]
    return change
