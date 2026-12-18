"""A recurring failure on the owner's machine reaches The Firm at most once a day.

Flood of 16-17 December 2026: the Mac's job check sent one message on almost every run,
about 50 a day. Each job's own alert was correctly withheld by the daily cool-down
(recurrence.should_alert), but the line job_verify prints before that decision -- that
the job is on the owner's machine and has no repair agent -- was not part of any block the
relay filter knew, so job_verify_notify.sh relayed it on every run.

Drives the real `job_verify._dispatch_alert` with `--alert log` (the wrapper's mode) the way
the Mac's scheduler does, a look every 30 minutes for a day, delegation answering "owner",
and passes each run's output through the real relay filter (`operator_facing`).
"""
from __future__ import annotations

import contextlib
import os
import datetime as real_dt
import io
import sys
import types
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import job_verify as jv  # noqa: E402
from job_verify_alert_filter import operator_facing  # noqa: E402
from jobs import recurrence  # noqa: E402

START = 1_800_000_000.0 - (1_800_000_000.0 % 86400) + 3600   # 01:00 UTC on a fixed day
LOOK = 1800.0


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(recurrence, "STATE", recurrence._DEFAULT_STATE)
    clock = [START]

    class FakeDate(real_dt.date):
        @classmethod
        def today(cls):
            d = real_dt.datetime.fromtimestamp(clock[0], real_dt.timezone.utc).date()
            return cls(d.year, d.month, d.day)

    fake = types.SimpleNamespace(date=FakeDate, datetime=real_dt.datetime, timezone=real_dt.timezone)
    monkeypatch.setattr(recurrence, "datetime", fake)
    monkeypatch.setattr(jv, "_dt", fake)
    monkeypatch.setattr(jv.time, "time", lambda: clock[0])
    monkeypatch.setattr(jv, "_NO_EMIT", False)
    monkeypatch.setattr(jv, "_delegate_repair", lambda job, failures, rec: (
        "owner", f"{job.name} runs on mac, the owner's own machine; no agent repairs it -- a task for the owner"))
    monkeypatch.setattr(jv, "_file_task", lambda job, rec, failures: None)
    monkeypatch.setattr(jv, "_send_telegram", lambda msg: pytest.fail("--alert log must not send"))
    return tmp_path, clock


def _run(job, failures) -> str:
    """One scheduled run of one failing job, as job_verify prints it (stderr)."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        print(f"job '{job.name}' FAILED:", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        jv._dispatch_alert("log", job.name, failures, job=job)
    return err.getvalue()


def test_a_recurring_owner_job_is_relayed_at_most_once_a_day(world):
    tmp, clock = world
    art = tmp / "config-drift.log"
    art.write_text("config-drift: 6 machine(s), 1 with drift, 0 unreachable\n")
    job = types.SimpleNamespace(name="mac-config-drift", machine="mac", delegate=True,
                                artifacts=[types.SimpleNamespace(path=str(art), max_age_hours=None)])
    failures = [f"{art}: regex '0 with drift, 0 unreachable' did not match"]
    relayed = []
    for k in range(48):                       # a day of looks, one every 30 minutes
        clock[0] = START + k * LOOK
        art.write_text(f"config-drift: run {k}, 1 with drift, 0 unreachable\n")   # rewritten each run
        os.utime(art, (clock[0], clock[0]))
        out = operator_facing(_run(job, failures))
        if out:
            relayed.append((k, out))
    assert len(relayed) <= 1, (
        f"a recurring failure on the owner's machine was relayed to The Firm on {len(relayed)} of 48 "
        f"runs in one day; the second said: {relayed[1][1][:200]!r}")
    assert relayed, "the failure never reached anyone: once a day is the promise, not never"
    first = relayed[0][1]
    assert "mac-config-drift" in first and "did not match" in first, (
        "the one message of the day must carry the failure itself, not only a decision line")
