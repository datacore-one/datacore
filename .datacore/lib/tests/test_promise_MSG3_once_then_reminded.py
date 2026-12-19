"""MSG-3: I get each problem once. The same problem is not re-sent until its cool-down ends,
but a problem that keeps going is reminded.

Kind: deterministic. Drives the real 3.0 `jobcheck.run` + `job_alerts` cooldown/reminder
bookkeeping the way the scheduler does -- one look every 30 minutes -- over four simulated
days, on a fake clock, with state in a tmp DATACORE_STATE.
Stood in for: the Telegram send (captured), and no repairer (so the problem is the
operator's, which is when messages are sent at all).

Seeded failure: one failing job seen 48 times a day for four days, in three shapes --
(a) the artifact is bad and never rewritten; (b) the artifact goes stale (max_age_hours 26)
because the producer died; (c) the producer rewrites the same bad artifact three times a day.
The promise holds when each shape yields at most one message per day (the cool-down) and at
least one on every later day (the reminder), and never 48 a day.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

import jobcheck

START = 1_800_000_000.0 - (1_800_000_000.0 % 86400) + 3600   # 01:00 UTC on a fixed day
LOOK = 1800.0
DAYS = 4


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    space = tmp_path / "space"
    (space / "ledger").mkdir(parents=True)
    sent: list[tuple[float, str]] = []
    return tmp_path, space, sent


def _write(path, t):
    path.write_text("FAILED: 3 rows rejected\n")
    os.utime(path, (t, t))


def _simulate(world, *, max_age_hours=None, rewrites_per_day=0):
    tmp, space, sent = world
    art = tmp / "producer.log"
    _write(art, START - 60)
    artifact_spec = {"path": str(art), "check": "regex", "arg": "^OK$"}
    if max_age_hours is not None:
        artifact_spec["max_age_hours"] = max_age_hours
    jobs = [{
        "name": "fixture-job",
        "machine": "box",
        "schedule": "*/30 * * * *",
        "cmd": "true",
        "on_fail": "telegram",
        "artifacts": [artifact_spec],
    }]
    no_repairer = SimpleNamespace(
        person_on=lambda m: None,
        resident_agent=lambda m: None,
        repairer=lambda m: None,
        owner=lambda: "owner",
    )
    looks = int(86400 / LOOK)
    every = looks // rewrites_per_day if rewrites_per_day else None
    for day in range(DAYS):
        for k in range(looks):
            now = START + (day * looks + k) * LOOK
            if every and k % every == 0 and (day or k):
                _write(art, now)
            jobcheck.run(
                jobs,
                "box",
                space,
                no_repairer,
                now=now,
                send_fn=lambda ch, msg, t=now: sent.append((t, msg)) or True,
            )
    per_day = [0] * DAYS
    for t, _ in sent:
        per_day[int((t - START) // 86400)] += 1
    return per_day


def _once_a_day_and_reminded(per_day, shape):
    assert per_day[0] >= 1, f"{shape}: the problem was never sent: {per_day}"
    assert all(n <= 1 for n in per_day), (
        f"{shape}: the same problem was re-sent inside its cool-down; messages per day {per_day}")
    assert all(n >= 1 for n in per_day[1:]), (
        f"{shape}: a problem that kept going was not reminded; messages per day {per_day}")


def test_a_bad_artifact_that_never_changes(world):
    _once_a_day_and_reminded(_simulate(world), "unchanged bad artifact")


def test_a_producer_that_died_and_its_artifact_goes_stale(world):
    per_day = _simulate(world, max_age_hours=26)
    assert all(n <= 1 for n in per_day), f"stale artifact re-sent inside its cool-down: {per_day}"
    assert sum(per_day[1:]) >= 2, f"a producer dead for four days was not reminded: {per_day}"


def test_a_producer_that_keeps_writing_the_same_failure(world):
    _once_a_day_and_reminded(_simulate(world, rewrites_per_day=3), "rewritten bad artifact")
