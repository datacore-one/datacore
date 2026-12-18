"""Deterministic min-heap scheduler, RFC 5545 RRULE recurrence, and fencing-token leases."""
from __future__ import annotations

import datetime as dt
import heapq
import re
from dataclasses import dataclass, field

from dateutil.relativedelta import relativedelta
from dateutil.rrule import rrulestr

_SHORTHAND_RE = re.compile(r"^(?:\.\+|\+\+|\+)(\d+)([dwmy])$")


@dataclass(frozen=True)
class ScheduledTask:
    task_id: str
    priority: int
    scheduled_ts: float
    created_ts: float
    overdue: bool = False

    def sort_key(self) -> tuple[int, int, float, float, str]:
        return (0 if self.overdue else 1, self.priority, self.scheduled_ts, self.created_ts, self.task_id)


class PriorityQueue:
    """Binary min-heap priority queue with deterministic lexicographic tie-breaking."""

    def __init__(self) -> None:
        self._heap: list[tuple[tuple[int, int, float, float, str], int, ScheduledTask]] = []
        self._seq: int = 0

    def push(self, task: ScheduledTask) -> None:
        self._seq += 1
        heapq.heappush(self._heap, (task.sort_key(), self._seq, task))

    def pop(self) -> ScheduledTask:
        return heapq.heappop(self._heap)[2]

    def __len__(self) -> int:
        return len(self._heap)


def next_occurrence(spec: str, after: dt.datetime) -> dt.datetime:
    """Compute next occurrence from RFC 5545 RRULE or Org shorthand (+Nd/+Nw/+Nm/+Ny)."""
    m = _SHORTHAND_RE.match(spec.strip())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        if n <= 0:
            raise ValueError(f"repeater interval must be positive: {spec!r}")
        deltas = {"d": relativedelta(days=n), "w": relativedelta(weeks=n),
                  "m": relativedelta(months=n), "y": relativedelta(years=n)}
        return after + deltas[unit]
    rule = rrulestr(spec, dtstart=after)
    nxt = rule.after(after, inc=False)
    if nxt is None:
        raise ValueError(f"RRULE produced no occurrence after {after.isoformat()}: {spec!r}")
    return nxt


@dataclass(frozen=True)
class Lease:
    task_id: str
    holder: str
    expires_at: float
    fencing_token: int


@dataclass
class LeaseTable:
    """Time-bounded leases with monotonic Kleppmann fencing tokens."""

    _leases: dict[str, Lease] = field(default_factory=dict)
    _epoch: int = 0

    def acquire(self, task_id: str, *, holder: str, now: float, ttl: float) -> Lease | None:
        cur = self._leases.get(task_id)
        if cur is not None and cur.expires_at > now and cur.holder != holder:
            return None
        self._epoch += 1
        lease = Lease(task_id=task_id, holder=holder, expires_at=now + ttl, fencing_token=self._epoch)
        self._leases[task_id] = lease
        return lease

    def validate_write(self, task_id: str, *, holder: str, fencing_token: int, now: float) -> bool:
        cur = self._leases.get(task_id)
        if cur is None:
            return False
        return cur.holder == holder and cur.fencing_token == fencing_token and cur.expires_at > now
