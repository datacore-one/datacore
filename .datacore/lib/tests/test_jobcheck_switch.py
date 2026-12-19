"""The switch from the old job check to the one check (fat-loss steps 11 and 12), by a marker in the space.

Every machine's schedule calls job_verify.py (directly or through job_verify_notify.sh), so the marker is
read there: with it, the run is the one check; without it, the old check runs as before. Once a day the
two are compared on the machine's real files; an unexplained difference removes the marker (owner,
13 December 2026). Under the marker the morning sweep and the escalation report do nothing (decided 4).
"""
import json
import sys
from pathlib import Path

import pytest

import job_verify as JV
import job_verify_alert_filter as F
import jobcheck_compare as C


@pytest.fixture
def space(tmp_path, monkeypatch):
    s = tmp_path / "2-datacore"
    (s / ".datacore").mkdir(parents=True)
    monkeypatch.setenv("DATACORE_STATE", str(tmp_path / "state"))
    monkeypatch.setattr(JV, "_jobcheck_space", lambda args: s)
    return s


def on(space):
    (space / ".datacore" / "jobcheck-phase").write_text("jobcheck\n")


def calls(monkeypatch, rc=1, out="OK 3 jobs 1 failing 1 filed 0 closed\nyours: repair of j on mac (it runs on your machine)"):
    seen = []

    def fake(argv):
        seen.append(argv)
        print(out)
        return rc
    import jobcheck
    monkeypatch.setattr(jobcheck, "main", fake)
    return seen


def test_without_the_marker_the_old_check_runs(space, monkeypatch):
    seen = calls(monkeypatch)
    monkeypatch.setattr(JV, "load_manifest", lambda p: [])
    JV.main(["--machine", "mac", "--manifest", str(space / "m.yaml")])
    assert seen == []


def test_with_the_marker_the_run_is_the_one_check(space, monkeypatch, capsys):
    on(space)
    monkeypatch.setattr(C, "compare", lambda m, p: {"unexplained": 0})
    seen = calls(monkeypatch)
    with pytest.raises(SystemExit) as e:
        JV.main(["--machine", "mac", "--manifest", "/x/manifest.yaml", "--alert", "log"])
    assert e.value.code == 1
    assert seen == [["run", "--machine", "mac", "--manifest", "/x/manifest.yaml", "--space", str(space), "--alert", "log"]]
    assert "yours: repair of j" in capsys.readouterr().out


def test_a_dry_run_stays_dry(space, monkeypatch):
    on(space)
    monkeypatch.setattr(C, "compare", lambda m, p: {"unexplained": 0})
    seen = calls(monkeypatch, rc=0)
    with pytest.raises(SystemExit):
        JV.main(["--machine", "mac", "--manifest", "/x/manifest.yaml", "--no-emit"])
    assert seen[0][-1] == "--dry"


def test_a_direct_alert_run_relays_only_what_became_a_persons(space, monkeypatch):
    on(space)
    monkeypatch.setattr(C, "compare", lambda m, p: {"unexplained": 0})
    calls(monkeypatch)
    sent = []
    monkeypatch.setattr(JV, "_send_command", lambda text: sent.append(text) or True)
    with pytest.raises(SystemExit):
        JV.main(["--machine", "hermes", "--manifest", "/x/manifest.yaml", "--alert", "command"])
    assert sent == ["yours: repair of j on mac (it runs on your machine)"]


def test_the_daily_comparison_runs_once_and_an_unexplained_difference_switches_this_machine_back(space, monkeypatch, capsys):
    on(space)
    runs = []
    monkeypatch.setattr(C, "compare", lambda m, p: runs.append(m) or {"unexplained": 0})
    calls(monkeypatch, rc=0)
    for _ in range(2):
        with pytest.raises(SystemExit):
            JV.main(["--machine", "mac", "--manifest", "/x/manifest.yaml"])
    assert runs == ["mac"]
    saved = list((Path(JV._state_dir()) / "jobcheck-compare").glob("mac-*.json"))
    assert len(saved) == 1 and json.loads(saved[0].read_text())["unexplained"] == 0
    saved[0].unlink()
    monkeypatch.setattr(C, "compare", lambda m, p: {"unexplained": 2})
    monkeypatch.setattr(JV, "load_manifest", lambda p: [])
    seen = calls(monkeypatch, rc=0)
    JV.main(["--machine", "mac", "--manifest", str(space / "m.yaml")])   # the old check runs this time
    assert seen == [] and (Path(JV._state_dir()) / "jobcheck-off").exists()
    assert "switched back to the old check" in capsys.readouterr().out


def test_a_comparison_that_cannot_run_counts_as_a_difference(space, monkeypatch):
    on(space)

    def broken(m, p):
        raise OSError("no old list")
    monkeypatch.setattr(C, "compare", broken)
    monkeypatch.setattr(JV, "load_manifest", lambda p: [])
    seen = calls(monkeypatch)
    JV.main(["--machine", "mac", "--manifest", str(space / "m.yaml")])
    assert seen == [] and (Path(JV._state_dir()) / "jobcheck-off").exists()


def test_the_wrapper_relays_only_the_lines_that_became_a_persons():
    """job_verify_notify.sh relays what the filter keeps: no summary line, one line per person's repair."""
    out = "OK 47 jobs 11 failing 2 filed 1 closed\nyours: repair of x on box (the job list gives it to a person)\n"
    assert F.operator_facing(out) == "yours: repair of x on box (the job list gives it to a person)"
    assert F.operator_facing("OK 5 jobs 0 failing 0 filed 0 closed\n") == ""


def test_under_the_marker_the_sweep_and_the_escalation_report_do_nothing(space, monkeypatch, capsys):
    on(space)
    import morning_repair as MR
    from jobs import autofix as AF
    monkeypatch.setattr(MR, "_jobcheck_space", lambda: space)
    monkeypatch.setattr(AF, "_jobcheck_space", lambda: space)
    monkeypatch.setattr(MR, "sweep", lambda: pytest.fail("the sweep ran"))
    monkeypatch.setattr(sys, "argv", ["morning_repair.py", "sweep"])
    assert MR.main() == 0
    monkeypatch.setattr(sys, "argv", ["autofix.py", "--escalations"])
    assert AF.main() == 0
    out = capsys.readouterr().out
    assert out.count("the one check") == 2


def test_review_2_a_repair_another_writer_changed_needs_a_person_again(tmp_path):
    import taskledger as L
    import taskrun as TR
    import jobcheck as JC
    s = tmp_path / "2-datacore"
    (s / "ledger").mkdir(parents=True)
    person = lambda a: a == "gregor"  # noqa: E731
    led = L.Ledger(s, "jobcheck@box")
    tid, _ = led.ensure("Repair x: failing on box", key="repair:x", state="TODO", tags=["AI"], assignee="winston")
    led.set(tid, check="true")
    assert not TR.approved(L.load(s)[0], tid, person, agent="winston", runner="winston@box")  # 16 Dec: a plan
    L.Ledger(s, "gregor@mac").set(tid, properties={"APPROVED_BY": "gregor (2026-12-16)"})  # a person approves
    assert TR.approved(L.load(s)[0], tid, person, agent="winston", runner="winston@box")
    led.set(tid, state="DONE", resolution="passed")
    L.Ledger(s, "winston@box").set(tid, reopen=True, state="TODO")            # an agent reopens: not the check's
    assert not TR.approved(L.load(s)[0], tid, person, agent="winston", runner="winston@box")
    L.Ledger(s, "winston@box").set(tid, title="Do something else")             # an agent changes the work
    led.set(tid, reopen=True, state="TODO", body="Job x fails", contract="c")  # the check reopens it later
    assert not TR.approved(L.load(s)[0], tid, person, agent="winston", runner="winston@box")


def test_review_6_a_difference_switches_this_machine_off_without_touching_the_shared_marker(space, monkeypatch):
    on(space)
    monkeypatch.setattr(C, "compare", lambda m, p: {"unexplained": 1})
    monkeypatch.setattr(JV, "load_manifest", lambda p: [])
    seen = calls(monkeypatch)
    JV.main(["--machine", "mac", "--manifest", str(space / "m.yaml")])
    JV.main(["--machine", "mac", "--manifest", str(space / "m.yaml")])            # still off the next run
    assert seen == [] and (space / ".datacore" / "jobcheck-phase").exists()
    assert (Path(JV._state_dir()) / "jobcheck-off").exists()


def test_review_7_a_crash_of_the_one_check_runs_the_old_check_that_hour(space, monkeypatch, capsys):
    on(space)
    monkeypatch.setattr(C, "compare", lambda m, p: {"unexplained": 0})
    import jobcheck

    def boom(argv):
        raise TypeError("bad")
    monkeypatch.setattr(jobcheck, "main", boom)
    monkeypatch.setattr(JV, "load_manifest", lambda p: [])
    JV.main(["--machine", "../../etc", "--manifest", str(space / "m.yaml")])
    assert "the one check crashed" in capsys.readouterr().out
    assert all(p.parent.name == "jobcheck-compare" for p in Path(JV._state_dir()).rglob("*.json"))


def test_review_4_a_no_emit_run_does_not_use_up_the_days_comparison(space, monkeypatch):
    on(space)
    monkeypatch.setattr(C, "compare", lambda m, p: pytest.fail("compared on a dry run"))
    calls(monkeypatch, rc=0)
    with pytest.raises(SystemExit):
        JV.main(["--machine", "mac", "--manifest", "/x/manifest.yaml", "--no-emit"])


def test_review_8_only_a_repair_that_became_a_persons_is_relayed():
    out = ("OK 3 jobs 2 failing 0 filed 0 closed\nignored: job #3 in the job list (no name)\n"
           "nobody to repair j on m: reported, nothing filed\n")
    assert F.operator_facing(out) == ""


def test_review_9_a_stale_line_does_not_explain_a_different_failure_beside_it():
    assert C.classify(None, ["/f: stale (age 9h exceeds 8h)"], False) == ("wall-age", True)
    assert C.classify(None, ["/f: stale (age 9h exceeds 8h)", "/g: does not exist"], False) == ("unexplained", False)


def test_switched_off_the_sweep_recheck_and_escalation_still_leave_files_their_contracts_read(space, monkeypatch, tmp_path, capsys):
    """Their three jobs stay in the job list until the old code goes (step 13); under the marker they do no work but
    leave what their contracts read, so the one check files no repair for the jobs it replaced."""
    on(space)
    import json as _j
    import morning_repair as MR
    from jobs import autofix as AF
    monkeypatch.setattr(MR, "_jobcheck_space", lambda: space)
    monkeypatch.setattr(AF, "_jobcheck_space", lambda: space)
    monkeypatch.setattr(MR, "STATE", tmp_path / "mr")
    monkeypatch.setattr(MR, "FRAGMENTS", tmp_path / "frag")
    for cmd in ("sweep", "recheck"):
        monkeypatch.setattr(sys, "argv", ["morning_repair.py", cmd])
        assert MR.main() == 0
    (swept,) = (tmp_path / "mr").glob("*.json")
    (frag,) = (tmp_path / "frag").glob("*/repairs.json")
    assert {"swept_at", "findings"} <= set(_j.loads(swept.read_text()))
    assert {"repaired", "still_failing"} <= set(_j.loads(frag.read_text()))
    monkeypatch.setattr(sys, "argv", ["autofix.py", "--escalations"])
    capsys.readouterr()
    assert AF.main() == 0
    assert capsys.readouterr().out.strip().splitlines()[-1].startswith("autofix: 0 repair(s) need a person")


def test_a_machine_switched_back_runs_the_sweep_and_the_escalation_report_again(space, monkeypatch):
    """Review, 13 December: the off switch was read by job_verify only, so the old sweep stayed off."""
    on(space)
    (Path(JV._state_dir())).mkdir(parents=True, exist_ok=True)
    (Path(JV._state_dir()) / "jobcheck-off").write_text("x\n")
    import morning_repair as MR
    from jobs import autofix as AF
    monkeypatch.setattr(MR, "_jobcheck_space", lambda: space)
    monkeypatch.setattr(AF, "_jobcheck_space", lambda: space)
    ran = []
    monkeypatch.setattr(MR, "sweep", lambda: ran.append("sweep") or 0)
    monkeypatch.setattr(sys, "argv", ["morning_repair.py", "sweep"])
    assert MR.main() == 0 and ran == ["sweep"]
