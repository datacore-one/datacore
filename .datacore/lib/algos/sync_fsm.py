"""Merkle Git Tree-OID comparator and explicit 6-state Sync Finite State Machine."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class SyncState(str, Enum):
    CLEAN = "CLEAN"
    AHEAD = "AHEAD"
    BEHIND = "BEHIND"
    DIVERGED = "DIVERGED"
    DIRTY = "DIRTY"
    CONFLICT = "CONFLICT"


class SyncAction(str, Enum):
    NOOP = "NOOP"
    PUSH = "PUSH"
    FAST_FORWARD = "FAST_FORWARD"
    MERGE_AND_PUSH = "MERGE_AND_PUSH"
    COMMIT_AND_SYNC = "COMMIT_AND_SYNC"
    HOLD_FOR_HUMAN = "HOLD_FOR_HUMAN"


@dataclass(frozen=True)
class SyncInput:
    ahead: int
    behind: int
    dirty: bool
    conflicted: bool
    head_tree_oid: str = ""
    last_synced_tree_oid: str = ""


@dataclass(frozen=True)
class SyncDecision:
    state: SyncState
    action: SyncAction
    reason: str


_TRANSITIONS: dict[SyncState, tuple[SyncAction, str]] = {
    SyncState.CLEAN: (SyncAction.NOOP, "repository already converged"),
    SyncState.AHEAD: (SyncAction.PUSH, "local commits ahead of remote"),
    SyncState.BEHIND: (SyncAction.FAST_FORWARD, "remote commits behind local"),
    SyncState.DIVERGED: (SyncAction.MERGE_AND_PUSH, "both local and remote advanced"),
    SyncState.DIRTY: (SyncAction.COMMIT_AND_SYNC, "uncommitted working-tree changes"),
    SyncState.CONFLICT: (SyncAction.HOLD_FOR_HUMAN, "unresolved conflict requires human review"),
}


def tree_oid_unchanged(head_tree_oid: str, last_synced_tree_oid: str) -> bool:
    """O(1) Merkle root equality check via Git tree OIDs."""
    return bool(head_tree_oid) and head_tree_oid == last_synced_tree_oid


def classify_state(inp: SyncInput) -> SyncState:
    """Classify repo into one of six mutually exclusive FSM states."""
    if inp.conflicted:
        return SyncState.CONFLICT
    if inp.dirty:
        return SyncState.DIRTY
    if inp.ahead > 0 and inp.behind > 0:
        return SyncState.DIVERGED
    if inp.ahead > 0:
        return SyncState.AHEAD
    if inp.behind > 0:
        return SyncState.BEHIND
    return SyncState.CLEAN


def decide_sync(inp: SyncInput) -> SyncDecision:
    """Pure FSM transition with O(1) Merkle tree-OID short-circuit."""
    state = classify_state(inp)
    if state is SyncState.CLEAN and tree_oid_unchanged(inp.head_tree_oid, inp.last_synced_tree_oid):
        return SyncDecision(SyncState.CLEAN, SyncAction.NOOP, "merkle tree OID unchanged")
    action, reason = _TRANSITIONS[state]
    return SyncDecision(state=state, action=action, reason=reason)
