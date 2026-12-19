"""Tests for jobcheck.py, written from SPEC.md before the code."""
import json
import os
import time
from pathlib import Path

import pytest

import jobcheck as J

L = J.L  # the task ledger the check writes through
NOW = time.time()


class Roster:
    """A fake roster: box has the agent winston, mac is the owner's machine."""
    def __init__(self, people=None, agents=None, sleeps=("mac",)):
        self.people = {"mac": "gregor"} if people is None else people
        self.agents = {"box": "winston", "nightshift": "miles"} if agents is None else agents
        self.sleeps = sleeps

    def person_on(self, m):
        return self.people.get(m)

    def resident_agent(self, m):
        return None if self.person_on(m) else self.agents.get(m)

    def repairer(self, m):
        """The chief of operations (miles), or the chief of staff (winston) on miles's own machine."""
        return next((a for a in ("miles", "winston") if a in self.agents.values() and a != self.resident_agent(m)), None)

    def owner(self):
        return "gregor"

    def always_on(self, m):
        return m not in self.sleeps


def write(p, text, age_h=0.0):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text if isinstance(text, bytes) else text.encode())
    t = NOW - age_h * 3600
    os.utime(p, (t, t))
    return str(p)


def job(name, path, check="exists", arg=None, machine="box", max_age=24, **extra):
    a = {"path": path, "check": check, "max_age_hours": max_age}
    if arg is not None:
        a["arg"] = arg
    return {"name": name, "machine": machine, "schedule": "hourly", "cmd": "x", "on_fail": "log",
            "artifacts": [a], **extra}


def fails(j, **kw):
    return J.check_job(j, now=kw.pop("now", NOW), **kw)


# ---- the job list ------------------------------------------------------------------

def test_the_local_list_replaces_same_name_in_place_and_adds_its_own_after(tmp_path):
    tracked = tmp_path / "manifest.yaml"
    local = tmp_path / "manifest.local.yaml"
    tracked.write_text(json.dumps({"version": 1, "jobs": [job("a", "/x"), job("b", "/x")]}))
    local.write_text(json.dumps({"version": 1, "jobs": [job("c", "/x"), job("a", "/y")]}))
    jobs, ignored = J.load(tracked, local)
    assert [j["name"] for j in jobs] == ["a", "b", "c"]
    assert jobs[0]["artifacts"][0]["path"] == "/y"
    assert ignored == []


def test_a_malformed_entry_is_reported_and_skipped_and_the_rest_are_checked(tmp_path):
    tracked = tmp_path / "manifest.yaml"
    tracked.write_text(json.dumps({"version": 1, "jobs": [
        {"machine": "box", "artifacts": []}, "not a job", job("ok", "/x"),
        {"name": "noart", "machine": "box", "artifacts": []}]}))
    jobs, ignored = J.load(tracked)
    assert [j["name"] for j in jobs] == ["ok"]
    assert len(ignored) == 3 and all("ignored" in i for i in ignored)


# ---- the one check -------------------------------------------------------------------

def test_a_missing_file_fails(tmp_path):
    assert fails(job("j", str(tmp_path / "none")))


def test_a_fresh_file_passes_and_a_stale_one_fails(tmp_path):
    p = write(tmp_path / "f", "x", age_h=2)
    assert fails(job("j", p, max_age=3)) == []
    assert "stale" in fails(job("j", p, max_age=1))[0]


def test_age_is_wall_clock_age_on_every_machine(tmp_path):
    """Step 5: counting from the last wake hid four real failures on the Mac (files 17 days old judged
    fresh after one night's sleep). Wall age gave the old check's verdict on all 30 Mac jobs."""
    p = write(tmp_path / "f", "x", age_h=10)
    assert fails(job("j", p, machine="mac", max_age=48)) == []
    assert "stale" in fails(job("j", p, machine="mac", max_age=1))[0]


def test_nonempty_and_min_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(J, "SLEEP", lambda s: None)
    e = write(tmp_path / "e", "")
    f = write(tmp_path / "f", "12345")
    assert fails(job("j", e, "nonempty")) and fails(job("j", f, "nonempty")) == []
    assert fails(job("j", f, "min_bytes", 6)) and fails(job("j", f, "min_bytes", 5)) == []
    assert fails(job("j", f, "min_bytes", "six"))


def test_json_has_keys(tmp_path):
    p = write(tmp_path / "j.json", json.dumps({"a": 1, "b": 2}))
    assert fails(job("j", p, "json_has_keys", ["a", "b"])) == []
    assert "c" in fails(job("j", p, "json_has_keys", ["a", "c"]))[0]
    assert fails(job("j", write(tmp_path / "bad", "{nope"), "json_has_keys", ["a"]))
    assert fails(job("j", write(tmp_path / "list", "[1]"), "json_has_keys", ["a"]))


def test_regex_matches_any_line_and_last_line_regex_only_the_last(tmp_path):
    p = write(tmp_path / "f", "title\n## Your Agenda\nresult: 3 failed\n\n")
    assert fails(job("j", p, "regex", r"^##\s+Your Agenda")) == []
    assert fails(job("j", p, "regex", r"^### Your Agenda"))
    assert fails(job("j", p, "last_line_regex", r"result: 3 failed")) == []
    assert fails(job("j", p, "last_line_regex", r"Your Agenda"))


def test_no_crash_finds_a_crash_marker_unless_the_run_ended_ok(tmp_path):
    crashed = write(tmp_path / "a", "start\nTraceback (most recent call last)\nboom\n")
    ended_ok = write(tmp_path / "b", "Traceback (most recent call last)\nresult: ok\n")
    clean = write(tmp_path / "c", "all good\n")
    assert fails(job("j", crashed, "no_crash"))
    assert fails(job("j", ended_ok, "no_crash")) == []
    assert fails(job("j", clean, "no_crash")) == []


def test_a_star_path_means_its_newest_match_and_today_is_the_local_date(tmp_path):
    write(tmp_path / "r-old.log", "bad", age_h=5)
    write(tmp_path / "r-new.log", "good", age_h=1)
    assert fails(job("j", str(tmp_path / "r-*.log"), "regex", "good")) == []
    today = time.strftime("%Y-%m-%d", time.localtime(NOW))
    write(tmp_path / f"{today}.md", "x")
    assert fails(job("j", str(tmp_path / "{today}.md"))) == []


def test_a_visitor_duty_must_be_written_in_this_session(tmp_path):
    p = write(tmp_path / "duty", "x", age_h=3)
    j = job("j", p, machine="mac", max_age=100)
    j["artifacts"][0]["since"] = "join"
    assert fails(j, join={"joined_at": NOW - 4 * 3600}) == []
    assert "not written since" in fails(j, join={"joined_at": NOW - 3600})[0]
    assert "unprovable" in fails(j, join=None)[0]
    j["artifacts"][0]["since"] = "arrival"
    assert fails(j, join={"joined_at": NOW - 60, "arrived_at": NOW - 4 * 3600}) == []


def test_a_gated_duty_is_judged_by_its_window(tmp_path):
    p = write(tmp_path / "duty", "x", age_h=30)
    j = job("j", p, machine="mac", max_age=1000, every="day", after="00:00")
    j["artifacts"][0]["since"] = "arrival"
    now = time.mktime(time.strptime(time.strftime("%Y-%m-%d 12:00", time.localtime(NOW)), "%Y-%m-%d %H:%M"))
    present = {"joined_at": now - 600, "arrived_at": now - 600}
    assert "window" in fails(j, now=now, join=present)[0]   # present since the window opened
    absent = {"joined_at": now - 20 * 3600, "arrived_at": now - 20 * 3600}
    assert fails(j, now=now, join=absent) == []            # not present since: not judged


def test_an_empty_file_is_read_once_more(tmp_path, monkeypatch):
    p = write(tmp_path / "f", "")
    monkeypatch.setattr(J, "SLEEP", lambda s: Path(p).write_text("done: 0 failed\n"))
    assert fails(job("j", p, "last_line_regex", "0 failed")) == []


def test_bad_input_is_a_failure_never_an_exception(tmp_path, monkeypatch):
    monkeypatch.setattr(J, "SLEEP", lambda s: None)
    garbage = write(tmp_path / "g", b"\xff\xfe\x00\x81binary")
    assert fails(job("j", garbage, "regex", "(unclosed"))
    assert fails(job("j", garbage, "json_has_keys", ["a"]))
    assert fails(job("j", str(tmp_path), "regex", "x"))       # a directory, not a file
    assert fails({"name": "j", "machine": "box", "artifacts": [{"check": "regex"}]})


def test_a_repository_behind_its_upstream_gives_only_that_failure(tmp_path, monkeypatch):
    p = write(tmp_path / "f", "x", age_h=100)
    j = job("j", p, max_age=1, require_synced_repos=["~/repo"])
    monkeypatch.setattr(J, "behind", lambda repo: 3)
    out = fails(j)
    assert len(out) == 1 and "behind" in out[0]
    monkeypatch.setattr(J, "behind", lambda repo: 0)
    assert "stale" in fails(j)[0]


# ---- verdicts and repairs ------------------------------------------------------------

@pytest.fixture
def space(tmp_path):
    s = tmp_path / "2-datacore"
    (s / "ledger").mkdir(parents=True)
    return s


def run(jobs, space, machine="box", roster=None, **kw):
    return J.run(jobs, machine, space, roster or Roster(), now=kw.pop("now", NOW), **kw)


def repairs(space):
    return [t for t in L.state_of(space)[0].values() if str(t.get("key", "")).startswith("repair:")]


def verdicts(space):
    out = []
    for f in (space / "log").glob("*/*.jsonl"):
        out += [json.loads(x) for x in f.read_text().splitlines()]
    return [e for e in out if e["type"] == "metric.attest"]


def test_one_verdict_per_job_per_run_and_none_on_a_dry_run(tmp_path, space):
    jobs = [job("good", write(tmp_path / "g", "x")), job("bad", str(tmp_path / "none")),
            job("elsewhere", str(tmp_path / "none"), machine="nightshift")]
    run(jobs, space)
    v = verdicts(space)
    assert sorted((e["data"]["job"], e["data"]["ok"]) for e in v) == [("bad", False), ("good", True)]
    assert all(e["data"]["metric"] == "job.verify" for e in v)
    run(jobs, space, dry=True)
    assert len(verdicts(space)) == 2 and len(repairs(space)) == 1


def test_a_failing_job_gets_exactly_one_repair_however_often_it_is_checked(tmp_path, space):
    jobs = [job("bad", str(tmp_path / "none"))]
    for _ in range(4):
        run(jobs, space)
    (r,) = repairs(space)
    assert r["key"] == "repair:bad" and r["state"] == "TODO" and r["assignee"] == "miles"   # not box's own agent
    assert "AI" in r["tags"] and r["job"] == "bad" and r["machine"] == "box"
    assert r["contract"] == J.contract(jobs[0])
    assert "jobcheck.py check --job bad --machine box --contract " + r["contract"] in r["check"]


def test_a_pass_closes_the_open_repair_even_after_the_agent_worked_on_it(tmp_path, space):
    p = tmp_path / "f"
    jobs = [job("j", str(p))]
    run(jobs, space)
    (r,) = repairs(space)
    agent = L.Ledger(space, "winston@box")
    agent.claim(r["id"])
    agent.set(r["id"], state="REVIEW")
    agent.release(r["id"])
    write(p, "x")
    out = run(jobs, space)
    assert L.state_of(space)[0][r["id"]]["state"] == "DONE"
    assert out["closed"] == 1


def test_after_a_pass_a_new_failure_reopens_the_same_repair(tmp_path, space):
    """Step 5: closing on a pass and filing anew on the next failure gave 697 repairs for 119 jobs in
    three months of real verdicts. One task per job, reopened, is the owner's target."""
    p = tmp_path / "f"
    j = job("j", str(p))
    run([j], space)
    (r,) = repairs(space)
    L.Ledger(space, "winston@box").set(r["id"], failures=2)
    write(p, "x")
    run([j], space)
    p.unlink()
    changed = dict(j, schedule="daily")
    out = run([changed], space)
    (again,) = repairs(space)
    assert again["id"] == r["id"] and again["state"] == "TODO" and out["filed"] == 1
    assert again["contract"] == J.contract(changed) and J.contract(changed) in again["check"]
    assert not again.get("failures")


def test_a_cancelled_repair_is_not_filed_again(tmp_path, space):
    jobs = [job("j", str(tmp_path / "none"))]
    run(jobs, space)
    (r,) = repairs(space)
    L.Ledger(space, "gregor@mac").set(r["id"], state="CANCELLED")
    out = run(jobs, space)
    assert len(repairs(space)) == 1 and out["filed"] == 0


def test_a_repair_on_a_persons_machine_or_a_host_job_is_a_persons_task(tmp_path, space):
    none = str(tmp_path / "none")
    run([job("m", none, machine="mac")], space, machine="mac")
    run([job("h", none, repair="host"), job("d", none, delegate=False)], space)
    by_job = {t["job"]: t for t in repairs(space)}
    assert by_job["m"]["assignee"] == "gregor"
    assert by_job["h"]["assignee"] == "gregor" and by_job["d"]["assignee"] == "gregor"
    assert all("AI" not in (t.get("tags") or []) for t in by_job.values())


def test_a_job_with_nobody_to_repair_it_is_reported_and_nothing_is_filed(tmp_path, space):
    roster = Roster(people={}, agents={})
    out = run([job("j", str(tmp_path / "none"), machine="hermes")], space, machine="hermes", roster=roster)
    assert repairs(space) == [] and any("nobody" in line for line in out["lines"])


def test_the_summary_line_and_one_message_only_when_a_repair_becomes_a_persons(tmp_path, space):
    """Owner, 6 December (B2): nobody is messaged per failing job; one line, once, when a repair is a person's."""
    jobs = [job("good", write(tmp_path / "g", "x")), job("bad", str(tmp_path / "none")),
            job("mine", str(tmp_path / "none"), repair="host")]
    out = run(jobs, space)
    assert out["lines"][0] == "OK 3 jobs 2 failing 2 filed 0 closed"
    assert out["lines"][1:] == ["yours: repair of mine on box (the job list gives it to a person)"]
    assert run(jobs, space)["lines"][1:] == []          # once: the next run says nothing more


def test_nothing_is_written_on_a_dry_run(tmp_path, space):
    out = run([job("bad", str(tmp_path / "none"))], space, dry=True)
    assert repairs(space) == [] and verdicts(space) == [] and out["filed"] == 1


# ---- the repair's own check ----------------------------------------------------------

def test_the_repair_check_passes_only_on_the_same_contract_and_a_pass(tmp_path):
    p = tmp_path / "f"
    j = job("j", str(p))
    sha = J.contract(j)
    no_pr = lambda: False  # noqa: E731
    assert J.check_repair([j], "j", "box", sha, pr_open=no_pr) == 1        # still failing
    write(p, "x")
    assert J.check_repair([j], "j", "box", sha, pr_open=no_pr) == 0        # fixed
    loosened = dict(j, artifacts=[dict(j["artifacts"][0], max_age_hours=10000)])
    assert J.check_repair([loosened], "j", "box", sha, pr_open=no_pr) == 1  # contract changed
    assert J.check_repair([], "j", "box", sha, pr_open=no_pr) == 1           # job deleted


def test_an_open_pull_request_counts_as_delivered(tmp_path):
    j = job("j", str(tmp_path / "none"))
    assert J.check_repair([j], "j", "box", J.contract(j), pr_open=lambda: True) == 0


def test_the_command_line_judges_a_sleeping_machine_by_wall_age_too(tmp_path, monkeypatch, capsys):
    """Step 5: the command line passed the Mac's last wake, which forgave lateness from before the sleep."""
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    if hasattr(J, "last_wake"):
        monkeypatch.setattr(J, "last_wake", lambda: NOW - 3600)  # woke an hour ago
    old = write(tmp_path / "f", "x", age_h=100)
    tracked = tmp_path / "manifest.yaml"
    tracked.write_text(json.dumps({"version": 1, "jobs": [job("j", old, machine="mac", max_age=12)]}))
    space = tmp_path / "2-datacore"
    (space / "ledger").mkdir(parents=True)
    assert J.main(["run", "--machine", "mac", "--manifest", str(tracked), "--space", str(space), "--dry"]) == 1
    assert capsys.readouterr().out.startswith("OK 1 jobs 1 failing")


# ---- the owner's answers of 6 December (decision board jobs-fat-loss) ---------------------

def runner(tmp_path):
    """The live overnight runner (the three-line approval change moved into it at step 8)."""
    import taskrun
    return taskrun


def test_a_repair_the_check_filed_is_a_plan_until_a_person_approves(tmp_path, space):
    """NS-9: a PR-only repair filed by jobcheck runs automatically; tampering by another agent voids approval."""
    TR, person = runner(tmp_path), (lambda a: a == "gregor")
    run([job("bad", str(tmp_path / "none"))], space)
    (r,) = repairs(space)
    assert TR.approved(L.load(space)[0], r["id"], person, agent="miles", runner="miles@dayshift")
    L.Ledger(space, "tris@hermes").set(r["id"], body="tampered instructions")
    assert not TR.approved(L.load(space)[0], r["id"], person, agent="miles", runner="miles@dayshift")
    L.Ledger(space, "gregor@mac").set(r["id"], properties={"APPROVED_BY": "gregor (2026-12-16)"})
    assert TR.approved(L.load(space)[0], r["id"], person, agent="miles", runner="miles@dayshift")


def test_a_repair_goes_to_an_agent_other_than_the_one_whose_job_failed(tmp_path, space):
    """Owner, 16 December 2026: an agent does not fix itself; another agent repairs its jobs."""
    run([job("on-box", str(tmp_path / "none")), job("on-ns", str(tmp_path / "none2"), machine="nightshift")],
        space, machine="box")
    run([job("on-box", str(tmp_path / "none")), job("on-ns", str(tmp_path / "none2"), machine="nightshift")],
        space, machine="nightshift")
    by_job = {t["job"]: t for t in repairs(space)}
    assert by_job["on-box"]["assignee"] == "miles"            # winston's machine: the chief of operations repairs
    assert by_job["on-ns"]["assignee"] == "winston"           # miles's machine: the chief of staff repairs


def test_a_cancelled_repair_stays_cancelled_after_the_job_passes_and_fails_again(tmp_path, space):
    """A2: a repair the owner cancels stays cancelled until he reopens it."""
    p = tmp_path / "f"
    jobs = [job("j", str(p))]
    run(jobs, space)
    (r,) = repairs(space)
    L.Ledger(space, "gregor@mac").set(r["id"], state="CANCELLED")
    write(p, "x")
    run(jobs, space)
    p.unlink()
    run(jobs, space)
    assert [t["state"] for t in repairs(space)] == ["CANCELLED"]


def test_the_error_text_never_decides_who_repairs(tmp_path, space, monkeypatch):
    """A3: the job list, not the error text, says which failures belong to a person."""
    monkeypatch.setattr(J, "SLEEP", lambda s: None)
    p = write(tmp_path / "f", "fatal: Permission denied; no space left on device\n")
    run([job("j", p, "last_line_regex", "ok")], space)
    (r,) = repairs(space)
    assert r["assignee"] == "miles" and "AI" in r["tags"]   # another agent (16 December)


def test_only_jobs_in_the_list_are_judged(tmp_path, space, monkeypatch):
    """B1: the morning sweep's own finders go; nothing outside the job list is judged or repaired."""
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    write(tmp_path / "state" / "morning-repair" / "2026-12-06.json", json.dumps({"findings": [{"id": "unit-x"}]}))
    out = run([], space)
    assert out["lines"] == ["OK 0 jobs 0 failing 0 filed 0 closed"] and repairs(space) == [] and verdicts(space) == []


# ---- real-data cases found at step 8 (dry runs on every machine, 13 December) ------------------

def _switched(p, on=True):
    (p / ".git").mkdir(parents=True, exist_ok=True)
    (p / ".datacore").mkdir(parents=True, exist_ok=True)
    if on:
        (p / ".datacore" / "ledger-phase").write_text("taskledger\n")
    return p


def test_the_space_is_the_system_space_when_it_runs_the_ledger_else_the_first_that_does(tmp_path):
    """On the pods the system role is unset and resolves to 0-personal (hermes, plur-claw, 13 Dec):
    verdicts and repairs go where the old check wrote them, the first space on the task ledger."""
    root = tmp_path / "Data"
    _switched(root / "0-personal", on=False)
    first = _switched(root / "1-datacore")
    _switched(root / "2-plur")
    assert J.home_space(root, "0-personal") == first
    system = _switched(root / "3-system")
    assert J.home_space(root, "3-system") == system
    assert J.home_space(tmp_path / "empty", "0-personal") is None


def test_the_job_list_beside_the_code_is_the_default_and_a_local_list_given_is_laid_over_it(tmp_path):
    """Runner checkouts (~/.datacore/v2-runner) run code beside their own job list, and the Mac's old
    default was manifest.local.yaml itself: given that file, the tracked list is still the base."""
    assert J.LIB == Path(J.__file__).resolve().parent
    tracked, local = tmp_path / "manifest.yaml", tmp_path / "manifest.local.yaml"
    tracked.write_text("jobs:\n- {name: a, machine: box, artifacts: [{path: /x}]}\n")
    local.write_text("jobs:\n- {name: b, machine: box, artifacts: [{path: /y}]}\n")
    assert [j["name"] for j in J.load_list(local)[0]] == ["a", "b"]
    assert [j["name"] for j in J.load_list(tracked)[0]] == ["a", "b"]


# ---- the independent review of 13 December (findings 1 to 12) -----------------------------------

def test_review_1_a_job_or_machine_name_a_shell_would_read_is_refused_at_the_door(tmp_path):
    tracked = tmp_path / "manifest.yaml"
    tracked.write_text("jobs:\n"
                       "- {name: 'x;touch${IFS}PWNED;#', machine: box, artifacts: [{path: /x}]}\n"
                       "- {name: 'a b', machine: box, artifacts: [{path: /x}]}\n"
                       "- {name: \"two\\nlines\", machine: box, artifacts: [{path: /x}]}\n"
                       "- {name: ok-job, machine: 'box;rm', artifacts: [{path: /x}]}\n"
                       "- {name: ok-job, machine: box, artifacts: [{path: /x}]}\n")
    jobs, ignored = J.load(tracked)
    assert [j["name"] for j in jobs] == ["ok-job"] and len(ignored) == 4


def test_review_1_the_repairs_check_is_quoted_for_the_shell(tmp_path, space):
    run([job("j", str(tmp_path / "none"))], space)
    (r,) = repairs(space)
    import shlex
    argv = shlex.split(r["check"])
    assert argv[argv.index("--job") + 1] == "j" and "--manifest" in argv


def test_review_3_a_broken_job_list_is_reported_and_never_stops_the_run(tmp_path):
    for text in ("jobs: 5\n", "jobs:\n- {name: [1], machine: box, artifacts: [{path: /x}]}\n",
                 "jobs: [\n", "- just a list\n", "jobs:\n- {name: {a: 1}, machine: box, artifacts: [{path: /x}]}\n"):
        p = tmp_path / "manifest.yaml"
        p.write_text(text)
        jobs, ignored = J.load(p)
        assert jobs == [] and ignored, text


def test_review_4_a_dry_run_files_nothing_and_says_nothing_has_become_a_persons(tmp_path, space):
    out = run([job("j", str(tmp_path / "none"), machine="mac")], space, machine="mac", dry=True)
    assert repairs(space) == [] and not any(l.startswith("yours:") for l in out["lines"])


def test_review_11_a_reopened_repair_takes_the_current_title_tags_and_assignee(tmp_path, space):
    p = tmp_path / "f"
    run([job("j", str(p))], space)
    write(p, "x")
    run([job("j", str(p))], space)
    p.unlink()
    run([job("j", str(p), repair="host")], space)
    (r,) = repairs(space)
    assert r["state"] == "TODO" and "AI" not in r["tags"] and r["assignee"] == "gregor"


def test_review_12_a_path_that_is_not_a_regular_file_fails_without_reading_it(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    assert "not a regular file" in fails(job("j", str(fifo), "nonempty"))[0]
    assert "not a regular file" in fails(job("j", str(fifo), "regex", "x"))[0]


def test_review_round2_a_broken_job_list_makes_the_run_fail_so_the_wrapper_relays_it(tmp_path, monkeypatch, capsys):
    """Verification pass, 13 December: a list that could not be read exited 0, so nobody heard of it."""
    tracked = tmp_path / "manifest.yaml"
    tracked.write_text("jobs: [\n")
    monkeypatch.setattr(J, "LiveRoster", lambda: None)
    space = tmp_path / "2-datacore"
    (space / "ledger").mkdir(parents=True)
    assert J.main(["run", "--machine", "box", "--manifest", str(tracked), "--space", str(space)]) == 1
    assert "ignored: the job list" in capsys.readouterr().out


def test_an_open_repair_held_by_the_failing_agent_moves_to_another(tmp_path, space):
    """Review of 16 December: repairs filed before the change stay assigned to the machine's own agent, whose
    runner now refuses them; the next check hands them to the repairer."""
    run([job("bad", str(tmp_path / "none"))], space)
    (r,) = repairs(space)
    L.Ledger(space, "jobcheck@box").set(r["id"], assignee="winston")     # as filed before 16 December
    run([job("bad", str(tmp_path / "none"))], space)
    (r,) = repairs(space)
    assert r["assignee"] == "miles"


def test_the_chief_of_staffs_approval_does_not_approve_a_check_filed_repair(tmp_path, space, monkeypatch):
    """Decision 1 says a person approves. On a box repair the chief of staff is the agent whose job failed."""
    TR, person = runner(tmp_path), (lambda a: a == "gregor")
    monkeypatch.setattr(TR, "chief_of_staff", lambda: "winston")
    run([job("bad", str(tmp_path / "none"))], space)
    (r,) = repairs(space)
    L.Ledger(space, "winston@winston").set(r["id"], properties={"APPROVED_BY": "winston (2026-12-16, review)"})
    assert not TR.approved(L.load(space)[0], r["id"], person, agent="miles", runner="miles@dayshift")
