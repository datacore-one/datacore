#!/usr/bin/env python3
"""The delegation depth an item records.

What is left of the old ledger's claim and create gates (check_claim,
check_create, check_budget, absent, check_override). Those gates ran inside the
old ledger's write path (ledger.policy.guarded_append and ledger_claim); both
were deleted with the old ledger on 6 December 2026, and the task ledger
(DIP-0034) records who assigned a task instead of gating it (assigning is the
approval). The one function still used is `recorded_hops`: the executor sets a
child run's `DATACORE_HOPS` from it (executors/base.py).
"""
from __future__ import annotations


def recorded_hops(payload: dict | None) -> int:
    """The delegation depth an item's payload records; 0 when absent or malformed."""
    hops = (payload or {}).get("hops", 0)
    return hops if type(hops) is int and hops >= 0 else 0
