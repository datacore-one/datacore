"""Pure resilience primitives: Token Bucket, AWS Full-Jitter Backoff, and 3-State Circuit Breaker."""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from enum import Enum


class BreakerState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass
class TokenBucket:
    """Token bucket rate limiter with injectable timestamp `now`."""

    capacity: float
    refill_per_sec: float
    tokens: float
    updated_at: float

    def allow(self, cost: float = 1.0, *, now: float) -> bool:
        if not math.isfinite(cost) or cost < 0:
            raise ValueError(f"cost must be finite and non-negative, got {cost}")
        elapsed = max(0.0, now - self.updated_at)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)
        self.updated_at = max(self.updated_at, now)
        if self.tokens < cost:
            return False
        self.tokens -= cost
        return True


def full_jitter_delay(
    attempt: int,
    *,
    base: float = 0.5,
    cap: float = 60.0,
    rng: random.Random | None = None,
) -> float:
    """AWS Exponential Backoff with Full Jitter: uniform in `[0, min(cap, base * 2**attempt)]`."""
    upper = min(cap, base * (2 ** min(max(0, attempt), 60)))
    gen = rng if rng is not None else random
    return gen.uniform(0.0, upper)


@dataclass
class CircuitBreaker:
    """Nygard 3-state circuit breaker (`CLOSED` -> `OPEN` -> `HALF_OPEN`)."""

    failure_threshold: int = 3
    recovery_timeout: float = 60.0
    state: BreakerState = BreakerState.CLOSED
    failures: int = 0
    opened_at: float = 0.0

    def allow(self, *, now: float) -> bool:
        if self.state is BreakerState.CLOSED:
            return True
        if self.state is BreakerState.OPEN and (now - self.opened_at) >= self.recovery_timeout:
            self.state = BreakerState.HALF_OPEN
            return True
        return False

    def record_success(self) -> None:
        self.failures = 0
        self.state = BreakerState.CLOSED

    def record_failure(self, *, now: float) -> None:
        self.failures += 1
        if self.state is BreakerState.HALF_OPEN or self.failures >= self.failure_threshold:
            self.state = BreakerState.OPEN
            self.opened_at = now
