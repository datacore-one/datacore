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
    assert seen == [["run", "--machine", "mac", "--manifest", "/x/manifest.yaml", "--space", str(space)]]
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


def test_the_daily_comparison_runs_once_and_an_unexplained_difference_removes_the_marker(space, monkeypatch, capsys):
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
    assert seen == [] and not (space / ".datacore" / "jobcheck-phase").exists()
    assert "the marker is removed" in capsys.readouterr().out


def test_a_comparison_that_cannot_run_counts_as_a_difference(space, monkeypatch):
    on(space)

    def broken(m, p):
        raise OSError("no old list")
    monkeypatch.setattr(C, "compare", broken)
    monkeypatch.setattr(JV, "load_manifest", lambda p: [])
    seen = calls(monkeypatch)
    JV.main(["--machine", "mac", "--manifest", str(space / "m.yaml")])
    assert seen == [] and not (space / ".datacore" / "jobcheck-phase").exists()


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
