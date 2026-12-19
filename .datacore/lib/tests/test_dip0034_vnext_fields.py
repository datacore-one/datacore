"""Tests for DIP-0034 vNext reserved fields and command/envelope separation."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import taskledger as L


def test_reserved_vnext_data_fields_preserved_on_replay_and_stripped_on_repeat(tmp_path: Path) -> None:
    writer = "miles@k3s-pod-7f9a"
    led = L.Ledger(tmp_path, writer)
    dep = led.add("Upstream task")
    tid = led.add(
        "Downstream recurring task",
        depends_on=[dep],
        rrule="FREQ=WEEKLY;BYDAY=MO",
        repeat="+1w",
        scheduled="2026-12-19",
        attempt_id="run-2026-12-19-001",
        fence_token=42,
    )
    assert L.check(tmp_path) == []
    tasks, problems = L.state_of(tmp_path)
    assert problems == []
    task = tasks[tid]
    assert task["depends_on"] == [dep]
    assert task["rrule"] == "FREQ=WEEKLY;BYDAY=MO"
    assert task["attempt_id"] == "run-2026-12-19-001"
    assert task["fence_token"] == 42

    # Closing a repeating task strips per-attempt bookkeeping (attempt_id, fence_token) on next occurrence
    led.set(tid, state="DONE")
    tasks2, problems2 = L.state_of(tmp_path)
    assert problems2 == []
    next_occ = [t for k, t in tasks2.items() if k != dep and k != tid][0]
    assert "attempt_id" not in next_occ
    assert "fence_token" not in next_occ
    assert next_occ["depends_on"] == [dep]
    assert next_occ["rrule"] == "FREQ=WEEKLY;BYDAY=MO"


def test_reserved_envelope_fields_reappend_and_command_isolation(tmp_path: Path) -> None:
    writer = "miles@box"
    led = L.Ledger(tmp_path, writer)
    tid = led.add("Baseline task")
    path = tmp_path / L.DIR / f"{writer}.jsonl"
    first_line = path.read_text(encoding="utf-8").splitlines()[0]
    first_ev = json.loads(first_line)

    ev2 = {
        "id": "ev-vnext-2",
        "writer": writer,
        "principal_id": "alt-principal",
        "instance_id": "miles-k3s-pod-99",
        "n": 2,
        "prev": L.sha(first_line),
        "lc": first_ev["lc"] + 1,
        "at": first_ev["at"],
        "type": "set",
        "task": tid,
        "attempt_id": "run-abc",
        "fence_token": 7,
        "sig": "ed25519:reserved-placeholder",
        "data": {"state": "NEXT", "depends_on": ["dep-1"]},
    }
    line2 = json.dumps(ev2, sort_keys=True, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line2)

    assert L.check(tmp_path) == []
    tasks, problems = L.state_of(tmp_path)
    assert problems == []
    assert tasks[tid]["state"] == "NEXT"
    assert tasks[tid]["depends_on"] == ["dep-1"]

    # Command payload is deep-copied (mutating result does not mutate source event)
    cmd1 = L.command_payload(ev2)
    cmd1["data"]["depends_on"].append("mutated")
    assert ev2["data"]["depends_on"] == ["dep-1"]

    # Conflict recovery reappend preserves immutable command payload across new envelope
    mine = path.read_text(encoding="utf-8")
    L.reappend(tmp_path, writer, base=first_line + "\n", mine=mine)
    replayed_ev2 = [e for e in L.parse(path.read_text(encoding="utf-8"), writer)[0] if e["id"] == "ev-vnext-2"][0]
    assert L.command_payload(replayed_ev2) == L.command_payload(ev2)
    assert set(L.command_payload(replayed_ev2)).issubset(L.COMMAND_FIELDS)
    assert not (set(L.command_payload(replayed_ev2)) & L.ENVELOPE_FIELDS)

    # Edge cases: non-dict input, non-string/whitespace principal_id falls back to writer, fence_token=0 preserved
    with pytest.raises(TypeError):
        L.command_payload(None)  # type: ignore[arg-type]
    weird = {**first_ev, "principal_id": "   ", "data": {"fence_token": 0}}
    weird_cmd = L.command_payload(weird)
    assert weird_cmd["principal_id"] == "miles"
    assert weird_cmd["fence_token"] == 0

    # Ledger.append refuses extra keys outside EXTRA_COMMAND_FIELDS
    with pytest.raises(ValueError, match="forbidden keys"):
        led.append("set", tid, {"state": "NEXT"}, extra={"writer": "forged@evil", "n": 999})
    with pytest.raises(ValueError, match="must be a mapping"):
        led.append("set", tid, {"state": "NEXT"}, extra="bad")  # type: ignore[arg-type]
