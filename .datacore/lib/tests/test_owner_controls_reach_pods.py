"""The owner's pause reaches every agent pod (owner, 14 December 2026, memory note ENG-2026-12-14-011: "fix it first").

The snooze (policies.yaml) and the app's per-agent pause (agent-control.json) are written where the chief of staff
and the app's daemon run. The publisher copies them, byte for byte, into the firm space (.datacore/controls/),
which every agent pod has and every run syncs; taskrun reads those copies with the same reader, after the sync,
and on a pod (--require-controls) refuses when no copy is there. Written before the code.
"""
import json
import subprocess
from pathlib import Path

import pytest

import owner_controls as OC
import taskledger as L
import taskrun as R

OWNER = "gregor@mac"
TODAY = "2026-12-14"
TRIS = "tris@tris"


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(R, "POLICIES", tmp_path / "no-local-cos" / "policies.yaml")


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def space_with_origin(tmp_path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    space = tmp_path / "8-firm"
    subprocess.run(["git", "clone", "-q", str(origin), str(space)], check=True, capture_output=True)
    for k, v in (("user.name", "box"), ("user.email", "box@example.org")):
        git("config", k, v, cwd=space)
    (space / "README").write_text("space\n")
    git("add", "README", cwd=space)
    git("commit", "-q", "-m", "first", cwd=space)
    git("push", "-q", "origin", "main", cwd=space)
    return space, origin


def remote(tmp_path, name):
    """The published copy on the remote's main (the publisher never touches the working tree), or None."""
    p = subprocess.run(["git", "--git-dir", str(tmp_path / "origin.git"), "show", f"main:.datacore/controls/{name}"],
                       capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else None


def cos(tmp_path, control=None, policy=None):
    d = tmp_path / "cos"
    d.mkdir(exist_ok=True)
    if control is not None:
        (d / "agent-control.json").write_text(control)
    if policy is not None:
        (d / "policies.yaml").write_text(policy)
    return d


# The publisher ---------------------------------------------------------------------------------------------------

def test_the_publisher_carries_both_controls_into_the_space_and_pushes_only_them(tmp_path):
    space, origin = space_with_origin(tmp_path)
    (space / "someone-elses.txt").write_text("not mine\n")  # another writer's uncommitted change stays as it is
    src = cos(tmp_path, control=json.dumps({"tris": {"paused": True}}), policy="snoozed_until: null\n")
    assert OC.publish(space, src) == "published"
    shown = git("--git-dir", str(origin), "show", "main:.datacore/controls/agent-control.json", cwd=tmp_path)
    assert json.loads(shown) == {"tris": {"paused": True}}
    assert git("--git-dir", str(origin), "show", "main:.datacore/controls/policies.yaml", cwd=tmp_path) == \
        "snoozed_until: null"
    assert (space / "someone-elses.txt").exists() and "someone-elses.txt" in git("status", "--short", cwd=space)
    head = git("rev-parse", "HEAD", cwd=space)
    assert OC.publish(space, src) == "unchanged" and git("rev-parse", "HEAD", cwd=space) == head


def test_no_pause_written_anywhere_is_published_as_an_empty_control(tmp_path):
    space, _ = space_with_origin(tmp_path)
    assert OC.publish(space, cos(tmp_path)) == "published"
    assert json.loads(remote(tmp_path, "agent-control.json")) == {}
    assert remote(tmp_path, "policies.yaml") is None


def test_a_resume_is_carried_too(tmp_path):
    space, _ = space_with_origin(tmp_path)
    src = cos(tmp_path, control=json.dumps({"tris": {"paused": True}}))
    OC.publish(space, src)
    (src / "agent-control.json").write_text(json.dumps({"tris": {"paused": False}}))
    assert OC.publish(space, src) == "published"
    assert json.loads(remote(tmp_path, "agent-control.json")) == {"tris": {"paused": False}}


def test_the_publisher_says_ok_or_fail_in_one_line(tmp_path, capsys):
    space, _ = space_with_origin(tmp_path)
    assert OC.main(["publish", "--space", str(space), "--from", str(cos(tmp_path))]) == 0
    assert capsys.readouterr().out.startswith("OK owner-controls ")
    assert OC.main(["publish", "--space", str(tmp_path / "missing"), "--from", str(cos(tmp_path))]) == 1
    assert capsys.readouterr().out.startswith("FAIL owner-controls ")


# The reader, inside taskrun ---------------------------------------------------------------------------------------

def work(space, title, assignee="tris"):
    return L.Ledger(space, OWNER).add(title, state="NEXT", tags=["AI"], assignee=assignee, check="true")


class Stand:
    def __init__(self):
        self.calls = []

    def __call__(self, task, plan_only, timeout):
        self.calls.append(task["title"])
        return "finished", "ok"


def go(spaces, execute, **kw):
    kw.setdefault("today", TODAY)
    kw.setdefault("people", lambda actor: actor == "gregor")
    kw.setdefault("sync", lambda space: True)
    kw.setdefault("guard", lambda space: None)
    kw.setdefault("escaped", lambda space, token: [])
    kw.setdefault("overnight", False)
    return R.run([Path(s) for s in spaces], TRIS, execute, **kw)


def carried(space, control=None, policy=None):
    d = Path(space) / ".datacore" / "controls"
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent-control.json").write_text(control if control is not None else "{}")
    if policy is not None:
        (d / "policies.yaml").write_text(policy)


def test_a_pause_carried_in_the_space_stops_the_agents_run(tmp_path):
    work(tmp_path, "Research the market")
    carried(tmp_path, json.dumps({"tris": {"paused": True}}))
    stand = Stand()
    rec = go([tmp_path], stand)
    assert stand.calls == [] and rec["stopped"].startswith("paused by the owner")


def test_the_owners_snooze_carried_in_the_space_stops_every_agent(tmp_path):
    work(tmp_path, "Research the market")
    carried(tmp_path, policy="snoozed_until: '2999-01-01T00:00:00+00:00'\n")
    stand = Stand()
    assert go([tmp_path], stand)["stopped"].startswith("paused by the owner") and stand.calls == []


def test_another_agents_pause_does_not_stop_this_one(tmp_path):
    work(tmp_path, "Research the market")
    carried(tmp_path, json.dumps({"mr-data": {"paused": True}, "tris": {"paused": False}}))
    stand = Stand()
    assert go([tmp_path], stand)["stopped"] is None and stand.calls == ["Research the market"]


def test_a_pause_that_arrives_with_the_sync_stops_the_run_even_with_nothing_queued(tmp_path):
    """The pause is read again after each space's sync: the copy on disk before it can be an hour old."""
    def sync(space):
        carried(space, json.dumps({"tris": {"paused": True}}))
        return True
    rec = go([tmp_path], Stand(), sync=sync)
    assert rec["stopped"].startswith("paused by the owner")


def test_a_carried_control_that_cannot_be_read_refuses(tmp_path):
    work(tmp_path, "Research the market")
    carried(tmp_path, "{not json")
    stand = Stand()
    assert go([tmp_path], stand)["stopped"].startswith("the pause control cannot be read") and stand.calls == []


def test_on_a_pod_no_carried_control_means_no_run(tmp_path, monkeypatch):
    work(tmp_path, "Research the market")
    stand = Stand()
    rec = go([tmp_path], stand, require_controls=True)
    assert stand.calls == [] and rec["stopped"].startswith("the owner's controls are not here")
    carried(tmp_path)
    # A pod carries a roster; CI's checkout has none (principals.yaml is private), so give it one here.
    import actor_identity
    roster = tmp_path / "principals.yaml"
    roster.write_text("principals: {}\n")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", roster)
    assert go([tmp_path], Stand(), require_controls=True)["stopped"] is None


def test_require_controls_on_the_command_line_and_its_stop_is_a_failed_run(tmp_path, monkeypatch):
    got = {}
    monkeypatch.setattr(R, "run", lambda spaces, writer, execute, **kw: got.update(kw) or
                        {"stopped": "the owner's controls are not here: x"})
    assert R.main(["run", "--writer", TRIS, "--space", str(tmp_path), "--executor", "standin", "--offline",
                   "--require-controls"]) == 3
    assert got["require_controls"] is True


# Review of PR 508, round 1 -----------------------------------------------------------------------------------------

def test_a_resume_reaches_a_paused_pod_the_paused_run_still_syncs(tmp_path):
    work(tmp_path, "Research the market")
    carried(tmp_path, json.dumps({"tris": {"paused": True}}))
    syncs = []

    def sync(space):
        syncs.append(space)
        carried(space, json.dumps({"tris": {"paused": False}}))
        return True
    stand = Stand()
    rec = go([tmp_path], stand, sync=sync)
    assert syncs and rec["stopped"] is None and stand.calls == ["Research the market"]


def test_a_copy_in_a_space_that_sat_out_does_not_count(tmp_path):
    firm, other = tmp_path / "3-firm", tmp_path / "1-datacore"
    firm.mkdir()
    other.mkdir()
    carried(firm, "{}")  # an old "nobody paused" copy, in a space that cannot sync now
    work(other, "Research the market")
    stand = Stand()
    rec = go([firm, other], stand, sync=lambda space: space != firm, require_controls=True)
    assert stand.calls == [] and rec["stopped"].startswith("the owner's controls are not here")


def test_the_committed_copy_counts_not_an_edit_in_the_working_tree(tmp_path):
    space, origin = space_with_origin(tmp_path)
    OC.publish(space, cos(tmp_path, control=json.dumps({"tris": {"paused": True}})))
    (space / ".datacore/controls").mkdir(parents=True, exist_ok=True)
    (space / ".datacore/controls/agent-control.json").write_text("{}")  # an agent un-pausing itself on disk
    work(space, "Research the market")
    stand = Stand()
    rec = go([space], stand, require_controls=True)
    assert stand.calls == [] and rec["stopped"].startswith("paused by the owner")


def test_a_publish_that_could_not_push_is_pushed_on_the_next_run(tmp_path):
    space, origin = space_with_origin(tmp_path)
    git("remote", "set-url", "origin", str(tmp_path / "nowhere.git"), cwd=space)
    src = cos(tmp_path, control=json.dumps({"tris": {"paused": True}}))
    with pytest.raises(Exception):
        OC.publish(space, src)
    git("remote", "set-url", "origin", str(origin), cwd=space)
    assert OC.publish(space, src) == "published"
    shown = git("--git-dir", str(origin), "show", "main:.datacore/controls/agent-control.json", cwd=tmp_path)
    assert json.loads(shown) == {"tris": {"paused": True}}


def test_the_publisher_refuses_a_branch_other_than_main(tmp_path):
    space, _ = space_with_origin(tmp_path)
    git("checkout", "-q", "-b", "elsewhere", cwd=space)
    with pytest.raises(RuntimeError, match="main"):
        OC.publish(space, cos(tmp_path))


def test_only_the_pause_is_published(tmp_path):
    space, _ = space_with_origin(tmp_path)
    src = cos(tmp_path, control=json.dumps({"tris": {"paused": True, "reason": "private note"}}),
              policy="enabled: true\nsnoozed_until: null\npaused_cadences: [secret-cadence]\n"
                     "attention_overrides: {someone: {force_band: red}}\n")
    OC.publish(space, src)
    text = remote(tmp_path, "policies.yaml") + remote(tmp_path, "agent-control.json")
    assert "secret-cadence" not in text and "someone" not in text and "private note" not in text
    assert json.loads(remote(tmp_path, "agent-control.json")) == {"tris": {"paused": True}}


def test_a_control_that_cannot_be_read_on_the_box_makes_every_pod_refuse(tmp_path):
    space, _ = space_with_origin(tmp_path)
    OC.publish(space, cos(tmp_path, control="{not json"))
    work(space, "Research the market")
    stand = Stand()
    assert go([space], stand)["stopped"].startswith("the pause control cannot be read") and stand.calls == []


def test_on_a_pod_a_missing_roster_refuses_the_agents_other_names_would_be_missed(tmp_path, monkeypatch):
    import actor_identity
    monkeypatch.setattr(actor_identity, "PRINCIPALS", tmp_path / "absent.yaml")
    carried(tmp_path)
    work(tmp_path, "Research the market")
    stand = Stand()
    assert go([tmp_path], stand, require_controls=True)["stopped"].startswith("the owner's controls are not here")


def test_the_publishers_commit_is_not_an_escape_from_the_task_but_an_agents_edit_is(tmp_path):
    space, origin = space_with_origin(tmp_path)
    OC.publish(space, cos(tmp_path, control=json.dumps({"tris": {"paused": True}}),
                          policy="snoozed_until: null\n"))
    git("pull", "-q", "origin", "main", cwd=space)
    published = git("rev-parse", "HEAD", cwd=space)
    token = {"writer": "winston@winston", "is_person": lambda a: False, "same_agent": lambda a, b: False}
    for name in ("agent-control.json", "policies.yaml"):
        assert R.added_here(space, token, published, f".datacore/controls/{name}")
    (space / ".datacore/controls/agent-control.json").write_text("{}")
    git("commit", "-q", "-am", "un-pause myself", cwd=space)
    assert not R.added_here(space, token, git("rev-parse", "HEAD", cwd=space), ".datacore/controls/agent-control.json")


def test_a_publish_never_pushes_other_local_work(tmp_path):
    """Local commits on the publishing machine can be held for a person: only the controls commit is pushed."""
    space, origin = space_with_origin(tmp_path)
    (space / "code.py").write_text("held for a person\n")
    git("add", "code.py", cwd=space)
    git("commit", "-q", "-m", "agent commit held for a person", cwd=space)
    before = git("status", "--porcelain", cwd=space)
    assert OC.publish(space, cos(tmp_path, control=json.dumps({"tris": {"paused": True}}))) == "published"
    log = git("--git-dir", str(origin), "log", "--format=%s", "main", cwd=tmp_path)
    assert "agent commit held for a person" not in log and log.startswith("owner controls")
    assert git("status", "--porcelain", cwd=space) == before  # the shared working tree is not touched


def test_a_paused_run_leaves_no_record_to_commit_every_fifteen_minutes(tmp_path):
    work(tmp_path, "Research the market")
    carried(tmp_path, json.dumps({"tris": {"paused": True}}))
    go([tmp_path], Stand())
    assert not (tmp_path / "log").exists()
