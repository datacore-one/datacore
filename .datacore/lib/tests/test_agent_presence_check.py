"""Which agent has stopped checking in: check-ins in the task ledger's log, read by Winston's 6-hourly check.

Each agent's heartbeat writes an `agent.checkin` into the space's log under its own writer; the check reads the
log, names an agent whose last check-in is more than twice its interval old (or that never checked in) in one
alert, and clears it once when the agent checks in again. Replaces the hub-based tests of the old ledger
(test_ledger_agent_checkin*.py), deleted with it on 6 December 2026.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import agent_presence_check as check
import taskledger

AGENTS = ("miles", "tris", "data", "winston")
INTERVAL = 1800          # every agent's heartbeat timer: 30 minutes
CYCLE = 6 * 3600         # Winston's check
START = 1_800_000_000.0  # seconds


class Env:
    def __init__(self, tmp: Path, monkeypatch):
        import actor_identity
        reg = tmp / "principals.yaml"
        reg.write_text("version: 1\nprincipals:\n"
                       "  miles: {kind: agent, writes_as: [miles, nightshift]}\n"
                       "  tris: {kind: agent, writes_as: [tris]}\n"
                       "  data: {kind: agent, writes_as: [data]}\n"
                       "  winston: {kind: agent, writes_as: [winston]}\n")
        monkeypatch.setattr(actor_identity, "PRINCIPALS", reg)
        monkeypatch.delenv("DATACORE_LEDGER_WRITER", raising=False)
        self.space = tmp / "space"
        self.space.mkdir()
        self.now = START
        self.sent: list[str] = []
        self.state_file = tmp / "presence-alerts.json"

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def checkin(self, agent: str, actor: str | None = None) -> dict:
        return check.checkin(self.space, agent=agent, interval_s=INTERVAL, actor=f"{actor or agent}@{agent}-host",
                             host=f"{agent}-host", clock=lambda: self.now)

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return True

    def run_check(self, send=None) -> dict:
        return check.run(self.space, agents=AGENTS, state_path=self.state_file, send=send or self.send,
                         now_ms=int(self.now * 1000))


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def all_check_in(env):
    for a in AGENTS:
        env.checkin(a)


def test_a_checkin_is_one_entry_in_the_space_log_under_the_agents_own_writer(env):
    entry = env.checkin("data")
    assert entry["writer"] == "data@data-host" and entry["type"] == "agent.checkin"
    assert entry["data"] == {"agent": "data", "host": "data-host", "interval_s": INTERVAL, "ts": int(START * 1000)}
    assert (env.space / "log" / "data@data-host").is_dir()
    assert taskledger.check(env.space) == []
    assert not (env.space / taskledger.DIR).exists(), "a check-in is a record, never a task"


def test_an_alias_writer_checks_in_for_its_principal_and_no_one_checks_in_for_another(env):
    assert env.checkin("miles", actor="nightshift")["data"]["agent"] == "miles"
    with pytest.raises(ValueError, match="checks in as 'tris'"):
        env.checkin("data", actor="tris")


def test_a_checkin_on_schedule_keeps_the_agent_ok(env):
    all_check_in(env)
    env.advance(INTERVAL)
    assert {a: p["state"] for a, p in check.read(env.space, agents=AGENTS, now_ms=int(env.now * 1000)).items()} \
        == {a: "ok" for a in AGENTS}


def test_a_stopped_agent_is_named_in_one_alert_within_one_cycle_and_cleared_on_resume(env):
    all_check_in(env)
    assert env.run_check()["alerted"] == []
    for _ in range(CYCLE // INTERVAL):  # everyone but tris keeps checking in
        env.advance(INTERVAL)
        for a in AGENTS:
            if a != "tris":
                env.checkin(a)
    first = env.run_check()
    assert first["alerted"] == ["tris"] and len(env.sent) == 1
    assert env.sent[0].startswith("⚠️ Agent not checking in: Tris: silent")
    assert env.run_check()["alerted"] == [] and len(env.sent) == 1, "one alert per silence"
    env.checkin("tris")
    resumed = env.run_check()
    assert resumed["cleared"] == ["tris"] and env.sent[-1].startswith("✅ Agent checking in again: Tris: ok")


def test_an_alert_that_could_not_be_sent_is_tried_again_next_cycle(env):
    failed = env.run_check(send=lambda _t: False)
    assert failed["alerted"] == [] and sorted(failed["unsent"]) == sorted(AGENTS)
    assert sorted(env.run_check()["alerted"]) == sorted(AGENTS)


def test_an_agent_that_never_checked_in_is_named(env):
    for a in AGENTS:
        if a != "data":
            env.checkin(a)
    result = env.run_check()
    assert result["alerted"] == ["data"]
    assert "Data: silent, never checked in" in env.sent[0]


def test_late_is_between_one_and_a_quarter_and_two_intervals(env):
    env.checkin("miles")
    env.advance(INTERVAL * 1.5)
    p = check.read(env.space, agents=("miles",), now_ms=int(env.now * 1000))["miles"]
    assert p["state"] == "late" and check.line("miles", p).startswith("Miles: late, last check-in 45 min ago")


def test_a_checkin_written_for_another_agent_is_not_counted(env):
    """A line in tris's log that names data does not count for data (written past the check-in door)."""
    taskledger.Log(env.space, "tris@tris-host", clock=lambda: "2027-01-15T08:00:00+00:00").write(
        "agent.checkin", {"agent": "data", "host": "x", "interval_s": INTERVAL, "ts": int(env.now * 1000)})
    assert check.read(env.space, agents=("data",), now_ms=int(env.now * 1000))["data"]["state"] == "silent"


def test_a_checkin_ahead_of_the_readers_clock_is_an_error_not_age_zero(env):
    env.advance(600)
    env.checkin("miles")
    p = check.read(env.space, agents=("miles",), now_ms=int((env.now - 600) * 1000))["miles"]
    assert p["state"] == "error" and "600 s ahead" in check.line("miles", p)


def test_the_briefing_shows_one_status_line_per_agent(env):
    all_check_in(env)
    env.advance(60)
    lines = check.briefing(env.space, agents=AGENTS, now_ms=int(env.now * 1000))
    assert [ln.split(":")[0] for ln in lines] == ["Data", "Miles", "Tris", "Winston"]
    assert all(": ok, checked in 60 s ago from " in ln for ln in lines)


def test_dry_run_sends_nothing_and_leaves_the_state_alone(env, monkeypatch, capsys):
    monkeypatch.setattr(check, "_send_default", lambda _t: pytest.fail("dry run sent"))
    rc = check.main(["check", "--dry-run", "--space", str(env.space), "--agents", "miles",
                     "--state", str(env.state_file)])
    assert rc == 0 and "WOULD SEND:" in capsys.readouterr().out
    assert not env.state_file.exists()


def test_the_checkin_command_writes_and_says_so(env, capsys):
    rc = check.main(["checkin", "--space", str(env.space), "--agent", "winston", "--interval", "900",
                     "--actor", "winston"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "written" and out["writer"].startswith("winston@")
    rc = check.main(["checkin", "--space", str(env.space), "--agent", "miles", "--interval", "900",
                     "--actor", "winston"])
    assert rc == 2
