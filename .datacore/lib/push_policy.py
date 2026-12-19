"""Host push policy helpers decoupled from legacy ledger_transport."""
from __future__ import annotations

import os
from pathlib import Path

PUSH_MODES = ("immediate", "scheduled")


def push_mode() -> str:
    """Return this host's push mode: ``immediate`` (default) or ``scheduled``."""
    value = os.environ.get("DATACORE_PUSH_MODE")
    if value is None:
        from actor_identity import _parse_env_file
        identity = os.environ.get(
            "DATACORE_IDENTITY_FILE",
            str(Path.home() / ".datacore" / "identity.env"),
        )
        value = _parse_env_file(Path(identity)).get("DATACORE_PUSH_MODE")
    value = (value or "").strip().lower()
    return value if value in PUSH_MODES else "immediate"


def push_policy(actor: str, *, urgent: bool = False) -> str:
    """Return ``now`` or ``deferred`` for an event authored by ``actor``."""
    if urgent or push_mode() != "scheduled":
        return "now"
    try:
        from actor_identity import principal_of
        _, entry = principal_of(actor)
    except Exception:  # noqa: BLE001 -- a registry problem must not hold events back
        return "now"
    return "deferred" if str(entry.get("kind") or "") == "agent" else "now"


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--actor", required=True)
    ap.add_argument("--urgent", action="store_true")
    ns = ap.parse_args()
    print(push_policy(ns.actor, urgent=ns.urgent))
