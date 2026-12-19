"""Lossless Org view hand-edit reconciliation for switched task-ledger spaces (TSK-11)."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

_HEADING_RE = re.compile(r"^(\*+) ")
_ID_RE = re.compile(r"^\s*:ID:\s*(\S+)\s*$")
_FIELDS = ("title", "state", "priority", "tags", "scheduled", "deadline", "body", "parent")


def _heading_blocks(text: str) -> list[tuple[int, int, str | None]]:
    """Return `(start, end, own_id)` line spans for top-level/nested headings."""
    lines = text.splitlines()
    blocks: list[tuple[int, int, str | None]] = []
    i = 0
    while i < len(lines):
        m = _HEADING_RE.match(lines[i])
        if not m:
            i += 1
            continue
        level = len(m.group(1))
        j, own, tid = i + 1, True, None
        while j < len(lines):
            mm = _HEADING_RE.match(lines[j])
            if mm and len(mm.group(1)) <= level:
                break
            if mm:
                own = False
            if own and tid is None:
                id_m = _ID_RE.match(lines[j])
                if id_m:
                    tid = id_m.group(1)
            j += 1
        blocks.append((i, j, tid))
        i = j
    return blocks


def hold_view_edit(space: Path, tid: str, change: str, body_text: str) -> bool:
    """Append ONE [NEEDS_REVIEW] inbox entry for an unclear/conflicting view edit (idempotent)."""
    inbox = Path(space) / "org" / "inbox.org"
    inbox.parent.mkdir(parents=True, exist_ok=True)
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
    inbox.write_text(existing + sep + entry, encoding="utf-8")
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


def _norm_current_field(current: dict, field: str):
    val = current.get(field)
    if field == "tags":
        return sorted(val or []) or None
    return val or None


def split_field_changes(
    space: Path, tid: str, b: dict, a: dict, current: dict
) -> dict:
    """Compute non-conflicting field updates; hold 3-way clashes in inbox.org instead of clobbering."""
    change: dict = {}
    for k in _FIELDS:
        if a[k] == b[k]:
            continue
        cur_val = _norm_current_field(current, k)
        if cur_val != b[k] and cur_val != a[k]:
            hold_view_edit(space, tid, f"conflict:{k}", f"Human {k}: {a[k]}\nLedger {k}: {cur_val}")
            continue
        change[k] = a[k]
    return change
