"""Google SRE Multi-Window Multi-Burn-Rate SLO Alerting and EWMA Anomaly Detection."""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum


class AlertSeverity(str, Enum):
    OK = "OK"
    TICKET = "TICKET"
    PAGE = "PAGE"


@dataclass(frozen=True)
class BurnRateResult:
    severity: AlertSeverity
    short_burn: float
    long_burn: float


def _burn_rate(errors: int, total: int, budget: float) -> float:
    if total <= 0 or budget <= 0.0:
        return 0.0
    return (errors / total) / budget


def evaluate_burn_rate(
    *,
    short_errors: int,
    short_total: int,
    long_errors: int,
    long_total: int,
    slo_target: float = 0.99,
    page_burn: float = 14.4,
    ticket_burn: float = 6.0,
) -> BurnRateResult:
    """Alert only when BOTH short and long windows exceed the burn-rate threshold."""
    budget = max(1e-9, 1.0 - slo_target)
    sb = _burn_rate(short_errors, short_total, budget)
    lb = _burn_rate(long_errors, long_total, budget)
    if sb >= page_burn and lb >= page_burn:
        return BurnRateResult(AlertSeverity.PAGE, sb, lb)
    if sb >= ticket_burn and lb >= ticket_burn:
        return BurnRateResult(AlertSeverity.TICKET, sb, lb)
    return BurnRateResult(AlertSeverity.OK, sb, lb)


@dataclass(frozen=True)
class EWMASample:
    mean: float
    std: float
    z_score: float
    is_anomaly: bool


@dataclass
class EWMA:
    """Streaming Exponentially Weighted Moving Average anomaly detector."""

    alpha: float = 0.2
    z_threshold: float = 3.0
    warmup: int = 5
    count: int = 0
    mean: float = 0.0
    variance: float = 0.0

    def update(self, value: float) -> EWMASample:
        if self.count == 0:
            self.mean, self.variance, self.count = value, 0.0, 1
            return EWMASample(mean=value, std=0.0, z_score=0.0, is_anomaly=False)
        diff = value - self.mean
        std = math.sqrt(max(self.variance, 1e-12))
        z = abs(diff) / std
        is_anom = self.count >= self.warmup and z > self.z_threshold
        self.mean += self.alpha * diff
        self.variance = (1.0 - self.alpha) * (self.variance + self.alpha * diff * diff)
        self.count += 1
        return EWMASample(mean=self.mean, std=std, z_score=z, is_anomaly=is_anom)
