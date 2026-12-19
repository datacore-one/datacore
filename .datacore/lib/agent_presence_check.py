#!/usr/bin/env python3
"""Winston's 6-hourly check: which agent has stopped checking in?

Why: on 2026-10-18 the 15-minute host probe (cos_fleet_probe.sh, TCP 22) said
Data's machine was up all morning while the Data agent itself was stuck. A host
answering is not an agent working. Each agent's heartbeat timer writes an
`agent.checkin` {agent, host, interval_s, ts} into the space's task-ledger log
(`checkin` below); this reads who stopped.

    agent_presence_check.py checkin  --space ~/Data/<space> --agent data --interval 1800
    agent_presence_check.py check    --space ~/Data/<space> --agents miles,tris,data,winston
    agent_presence_check.py briefing --space ... --agents ...      # one line per agent

`check` SENDS through this host's alert route. Use `--dry-run` to see what it
would send (the state file is left alone).

WRITE. `checkin` appends one entry to `<space>/log/<writer>/<YYYY-MM>.jsonl`
(taskledger.Log) under this host's writer (actor@machine); the hourly cycle
publishes it with git. It replaces `python3 -m ledger.checkin`, which went with
the old ledger (6 December 2026).

READ. The space's log on this machine (taskledger.log_entries), so the answer is
as fresh as the last pull. Presence is the latest check-in per agent, against
the interval that agent declared:

    ok      the last check-in is at most 1.25 intervals old (timer jitter)
    late    at most 2 intervals old
    silent  older than that, or no check-in at all from an expected agent
    error   the last check-in is ahead of this reader's clock

A check-in counts for an agent only when that agent is the principal its writer's
actor writes for (or, with no principal, the actor itself): one agent cannot
check in for another. The log's hash chain is what keeps a line from being
edited afterwards; there are no signatures in the task ledger.

ALERT. Through this host's own alert route (job_verify._send_command: the
`command:` in ~/.datacore/alerts.yaml, which on Winston's host is agent_alert.py
with Winston's bot; the test suite points it at nothing). No new Telegram
client, no credential read here. One alert per silence: an agent named once
stays in the state file (~/.datacore/state/agent-presence-alerts.json) until it
checks in again, and then one clear message is sent. A message that could not
be sent is not recorded, so the next cycle tries again.

The schedule is a repo-held template only (agent-presence-check.timer beside
this file); nothing here installs it. Exit 0 always for `check` unless the
read itself failed (exit 1), so a cron mail is never the alert channel.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import taskledger  # noqa: E402

DEFAULT_STATE = Path.home() / ".datacore" / "state" / "agent-presence-alerts.json"
CHECKIN = "agent.checkin"
OK_WITHIN = 1.25
LATE_WITHIN = 2.0
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


def agent_of(writer: str) -> str:
    """The agent a writer may check in as: the principal its actor writes for, or the actor's own base name."""
    from actor_identity import base_writer
    act = taskledger.actor(writer) or ""
    try:
        from actor_identity import principal_of
        name, _ = principal_of(act)
    except (ImportError, ValueError):
        name = None
    return name or base_writer(act)


def _valid(data) -> bool:
    return (isinstance(data, dict) and isinstance(data.get("agent"), str) and bool(_NAME.fullmatch(data["agent"]))
            and type(data.get("interval_s")) is int and data["interval_s"] > 0 and type(data.get("ts")) is int)


def checkin(space_dir, *, agent: str, interval_s: int, actor: str | None = None, host: str | None = None,
            clock=None) -> dict:
    """Write one check-in for `agent` into the space's log under this host's writer; the entry written."""
    if type(interval_s) is not int or interval_s <= 0:
        raise ValueError("interval_s must be a positive number of seconds")
    import actor_identity
    writer = taskledger.writer_here(actor)
    if agent_of(writer) != agent:
        raise ValueError(f"{writer!r} checks in as {agent_of(writer)!r}, not {agent!r}")
    now_ms = int((clock or time.time)() * 1000)
    data = {"agent": agent, "host": host or actor_identity.short_hostname(), "interval_s": interval_s, "ts": now_ms}
    return taskledger.Log(space_dir, writer).write(CHECKIN, data)


def state_of(age_s: float, interval_s: int) -> str:
    if age_s <= interval_s * OK_WITHIN:
        return "ok"
    if age_s <= interval_s * LATE_WITHIN:
        return "late"
    return "silent"


def presence(entries, now_ms: int, *, agents=()) -> dict[str, dict]:
    """{agent: {state, last_ts, age_s, interval_s, host, actor}} for every agent that checked in or is expected."""
    latest: dict[str, dict] = {}
    for e in entries:
        data = e.get("data")
        if e.get("type") != CHECKIN or not _valid(data) or data["agent"] != agent_of(e["writer"]):
            continue
        if data["agent"] not in latest or data["ts"] > latest[data["agent"]]["data"]["ts"]:
            latest[data["agent"]] = e
    out: dict[str, dict] = {}
    for agent in sorted(set(agents) | set(latest)):
        e = latest.get(agent)
        if e is None:
            out[agent] = {"state": "silent", "last_ts": None, "age_s": None, "interval_s": None,
                          "host": None, "actor": None}
            continue
        p = e["data"]
        if p["ts"] > now_ms:  # negative age is an error, never "just now": this reader's clock and the writer's disagree
            out[agent] = {"state": "error", "last_ts": p["ts"], "age_s": None, "interval_s": p["interval_s"],
                          "host": p.get("host"), "actor": e["writer"],
                          "error": f"its last check-in is {(p['ts'] - now_ms) // 1000} s ahead of this reader's clock"}
            continue
        age_s = (now_ms - p["ts"]) // 1000
        out[agent] = {"state": state_of(age_s, p["interval_s"]), "last_ts": p["ts"], "age_s": age_s,
                      "interval_s": p["interval_s"], "host": p.get("host"), "actor": e["writer"]}
    return out


def _span(seconds) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min"
    if seconds < 48 * 3600:
        return f"{round(seconds / 3600)} h"
    return f"{round(seconds / 86400)} days"


def line(agent: str, p: dict) -> str:
    """One plain status line, starting with the agent's name."""
    name = agent.capitalize()
    if p.get("last_ts") is None:
        return f"{name}: silent, never checked in"
    if p["state"] == "error":
        return f"{name}: error, {p.get('error') or 'its check-in time cannot be read'}"
    every, ago = _span(p["interval_s"]), _span(p["age_s"])
    where = f" from {p['host']}" if p.get("host") else ""
    if p["state"] == "ok":
        return f"{name}: ok, checked in {ago} ago{where} (every {every})"
    return f"{name}: {p['state']}, last check-in {ago} ago{where}, expected every {every}"


def read(space_dir, *, agents, now_ms: int | None = None) -> dict:
    """Presence from the space's log on this machine."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    return presence(taskledger.log_entries(Path(space_dir)), now, agents=agents)


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _save(path: Path, data: dict) -> None:
    from file_utils import atomic_write_text
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def _send_default(text: str) -> bool:
    import alert_route
    return alert_route.send_command(text)


def run(space_dir, *, agents, state_path=DEFAULT_STATE, send: Callable[[str], bool] | None = None,
        now_ms: int | None = None) -> dict:
    """One cycle. {alerted, cleared, unsent, presence}."""
    send = send or _send_default
    pres = read(space_dir, agents=agents, now_ms=now_ms)
    state_path = Path(state_path)
    alerted_before = _load(state_path)
    alerted, cleared, unsent = [], [], []
    for agent in sorted(pres):
        p = pres[agent]
        if p["state"] != "ok" and agent not in alerted_before:
            text = (f"⚠️ Agent not checking in: {line(agent, p)}. "
                    f"Its host may still answer; the agent itself has not said it is working.")
            if send(text):
                alerted.append(agent)
                alerted_before[agent] = {"state": p["state"], "last_ts": p["last_ts"]}
            else:
                unsent.append(agent)
        elif p["state"] == "ok" and agent in alerted_before:
            if send(f"✅ Agent checking in again: {line(agent, p)}."):
                cleared.append(agent)
                del alerted_before[agent]
            else:
                unsent.append(agent)
    _save(state_path, alerted_before)
    return {"alerted": alerted, "cleared": cleared, "unsent": unsent, "presence": pres}


def briefing(space_dir, *, agents, now_ms: int | None = None) -> list[str]:
    """The /today block: one line per agent, sorted by name."""
    pres = read(space_dir, agents=agents, now_ms=now_ms)
    return [line(a, pres[a]) for a in sorted(pres)]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("checkin", "check", "briefing"))
    ap.add_argument("--space", required=True)
    ap.add_argument("--agents", help="comma-separated: the agents expected to check in (check, briefing)")
    ap.add_argument("--agent", help="the agent checking in, as the principals registry names it (checkin)")
    ap.add_argument("--interval", type=int, help="seconds between this agent's check-ins (checkin)")
    ap.add_argument("--actor", default=None, help="the writer's actor (checkin; default: this host's declared actor)")
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the alerts instead of sending them; the state file is not touched")
    a = ap.parse_args(argv)
    space = Path(a.space).expanduser()
    if a.cmd == "checkin":
        if not a.agent or not a.interval:
            ap.error("checkin needs --agent and --interval")
        try:
            entry = checkin(space, agent=a.agent, interval_s=a.interval, actor=a.actor)
        except ValueError as exc:
            print(f"agent_presence_check: check-in refused: {exc}", file=sys.stderr)
            return 2
        print(json.dumps({"status": "written", "writer": entry["writer"], "n": entry["n"]}, sort_keys=True))
        return 0
    if not a.agents:
        ap.error(f"{a.cmd} needs --agents")
    agents = tuple(x.strip() for x in a.agents.split(",") if x.strip())
    try:
        if a.cmd == "briefing":
            lines = briefing(space, agents=agents)
            print(json.dumps({"lines": lines}) if a.json else "\n".join(lines))
            return 0
        if a.dry_run:
            import tempfile
            with tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "state.json"
                if Path(a.state).exists():
                    state.write_text(Path(a.state).read_text())
                result = run(space, agents=agents, state_path=state,
                             send=lambda text: print("WOULD SEND:", text) or True)
        else:
            result = run(space, agents=agents, state_path=Path(a.state))
    except Exception as exc:  # noqa: BLE001 -- say what failed, in one line
        print(f"agent_presence_check: could not read presence ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 1
    print(json.dumps({k: v for k, v in result.items() if k != "presence" or a.json}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
