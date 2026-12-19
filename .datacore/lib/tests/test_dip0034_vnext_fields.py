"""Tests for DIP-0034 vNext reserved fields and command/envelope separation."""
from __future__ import annotations

import json
from pathlib import Path

import taskledger as L


def test_reserved_vnext_data_fields_preserved_on_replay(tmp_path: Path) -> None:
    writer = "miles@k3s-pod-7f9a"
    led = L.Ledger(tmp_path, writer)
    dep = led.add("Upstream task")
    tid = led.add(
        "Downstream recurring task",
        depends_on=[dep],
        rrule="FREQ=WEEKLY;BYDAY=MO",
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


def test_reserved_envelope_fields_tolerated_and_command_separated(tmp_path: Path) -> None:
    writer = "miles@box"
    led = L.Ledger(tmp_path, writer)
    tid = led.add("Baseline task")
    path = tmp_path / L.DIR / f"{writer}.jsonl"
    first_line = path.read_text(encoding="utf-8").splitlines()[0]
    first_ev = json.loads(first_line)

    # Append a vNext-shaped event with explicit principal_id/instance_id/attempt_id/fence_token/sig
    ev2 = {
        "id": "ev-vnext-2",
        "writer": writer,
        "principal_id": "miles",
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

    # Command payload excludes mutable transport envelope fields
    cmd1 = L.command_payload(ev2)
    rewrapped = {
        **ev2,
        "n": 99,
        "prev": "different-prev-hash",
        "lc": 500,
        "instance_id": "miles-k3s-pod-100",
        "sig": "different-sig",
    }
    cmd2 = L.command_payload(rewrapped)
    assert cmd1 == cmd2
    assert set(cmd1).issubset(L.COMMAND_FIELDS)
    assert not (set(cmd1) & L.ENVELOPE_FIELDS)
    assert cmd1["principal_id"] == "miles"
    assert cmd1["attempt_id"] == "run-abc"
    assert cmd1["fence_token"] == 7

    # Fallback principal_id derivation from writer when explicit principal_id absent
    assert L.command_payload(first_ev)["principal_id"] == "miles"
