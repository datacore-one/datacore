"""Hybrid Logical Clocks (Kulkarni et al. 2014) and content-addressed event snapshots."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Generic, Mapping, Sequence, TypeVar

T = TypeVar("T")


@dataclass(frozen=True, order=True)
class HLC:
    """Hybrid Logical Clock: strict total order `(pt_ms, lc, actor)` resilient to clock skew."""

    pt_ms: int
    lc: int
    actor: str

    @classmethod
    def zero(cls, actor: str) -> HLC:
        return cls(pt_ms=0, lc=0, actor=actor)

    def tick(self, now_ms: int | None = None) -> HLC:
        wall = int(time.time() * 1000) if now_ms is None else now_ms
        if wall > self.pt_ms:
            return HLC(pt_ms=wall, lc=0, actor=self.actor)
        return HLC(pt_ms=self.pt_ms, lc=self.lc + 1, actor=self.actor)

    def receive(self, remote: HLC, now_ms: int | None = None) -> HLC:
        wall = int(time.time() * 1000) if now_ms is None else now_ms
        top = max(self.pt_ms, remote.pt_ms, wall)
        if top == self.pt_ms and top == remote.pt_ms:
            lc = max(self.lc, remote.lc) + 1
        elif top == self.pt_ms:
            lc = self.lc + 1
        elif top == remote.pt_ms:
            lc = remote.lc + 1
        else:
            lc = 0
        return HLC(pt_ms=top, lc=lc, actor=self.actor)

    def format(self) -> str:
        return f"{self.pt_ms:016d}:{self.lc:06d}:{self.actor}"

    @classmethod
    def parse(cls, raw: str) -> HLC:
        parts = raw.split(":", 2)
        if len(parts) != 3:
            raise ValueError(f"invalid HLC token: {raw!r}")
        return cls(pt_ms=int(parts[0]), lc=int(parts[1]), actor=parts[2])


@dataclass(frozen=True)
class Snapshot(Generic[T]):
    """Content-addressed materialized state checkpoint for O(delta) event replay."""

    digest: str
    offset: int
    state: T


def tip_digest(writer_tips: Mapping[str, str]) -> str:
    """Deterministic SHA-256 over sorted per-writer log tip hashes."""
    payload = json.dumps(sorted(writer_tips.items()), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def replay_with_snapshot(
    events: Sequence[Any],
    reducer: Callable[[T, Any], T],
    *,
    initial: T | None = None,
    snapshot: Snapshot[T] | None = None,
) -> tuple[T, int]:
    """Replay only tail events after `snapshot.offset`, returning `(state, replayed_count)`."""
    if snapshot is not None and 0 <= snapshot.offset <= len(events):
        state = snapshot.state
        tail = events[snapshot.offset :]
    else:
        state = initial  # type: ignore[assignment]
        tail = events
    for ev in tail:
        state = reducer(state, ev)
    return state, len(tail)
