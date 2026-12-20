"""distribute.sh keeps going when a machine drops off mid-run (2026-10-01).

The Mac's run on 2026-10-01 22:56 lost the box between delivery and the drift
check. The drift check's ssh sits in `out="$(...)"` under `set -e`, so the
failed ssh ended the whole script with exit 255: no drift report, no
cross-machine comparison, and the reason was invisible in the log. An
unreachable machine must be reported by name and the run must still compare
the rest.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _creds_fleet_harness import Fleet  # noqa: E402


def test_a_machine_lost_before_the_drift_check_is_named_and_the_run_finishes(tmp_path):
    f = Fleet(tmp_path)
    f.central({"FIXTURE_API_KEY": "fixture-v1"})
    shutil.rmtree(tmp_path / "hosts" / "hostb")
    out = f.distribute()
    assert "hostb: could not audit" in out.stdout, out.stdout[-1500:] + out.stderr[-500:]
    assert "--- cross-machine check ---" in out.stdout, out.stdout[-1500:]
    assert out.returncode == 1, out.returncode


# ── an unchanged delivery restarts nothing (2026-10-01) ───────────────────────
#
# sync.sh stamps "# Generated: <time>" into every assembled .env, and the
# "was the env replaced" test compared whole-file hashes, so every run counted
# as a change and restarted every long-running consumer on every machine --
# a trading bot and the Telegram gateway among them -- on each Mac arrival.

def test_a_second_identical_delivery_does_not_count_as_a_replacement(tmp_path):
    f = Fleet(tmp_path)
    f.central({"FIXTURE_API_KEY": "fixture-v1"})
    f.distribute()
    log_before = f.ssh_log()
    f.distribute()
    second = f.ssh_log()[len(log_before):]
    assert "credential_access.py retire" in second, second[-800:]
    assert "--env-replaced" not in second, second[-800:]


def test_a_changed_value_still_counts_as_a_replacement(tmp_path):
    f = Fleet(tmp_path)
    f.central({"FIXTURE_API_KEY": "fixture-v1"})
    f.distribute()
    log_before = f.ssh_log()
    f.central({"FIXTURE_API_KEY": "fixture-v2"})
    f.distribute()
    assert "--env-replaced" in f.ssh_log()[len(log_before):]


# ── a delivery never restarts a running job (main session, 2026-10-01) ───────

def test_a_changed_delivery_defers_a_oneshot_job_and_restarts_nothing(tmp_path):
    f = Fleet(tmp_path)
    f.central({"FIXTURE_API_KEY": "fixture-v1"})
    f.distribute()
    unit = tmp_path / "hosts" / "hosta" / ".config/systemd/user/overnight.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Service]\nType=oneshot\nEnvironmentFile=%h/Data/.datacore/env/.env\n")
    f.central({"FIXTURE_API_KEY": "fixture-v2"})
    out = f.distribute()
    assert "deferred: overnight.service" in out.stdout, out.stdout[-1200:]
    assert "restarted overnight.service" not in out.stdout
    assert "RESTART FAILED overnight.service" not in out.stdout


# ── a delivery never dirties a machine's git checkout (main session, 2026-10-02) ──
#
# The box and the overnight machine get their code from git. Copying the Mac's
# credential_access.py over their tracked copy left it modified, and the
# overnight run's git preflight refused every run of the night of 2026-10-01.
# A machine whose checkout tracks the file gets it by its own pull, not by copy.

def test_a_file_the_machines_git_checkout_tracks_is_not_copied_over(tmp_path):
    import subprocess as sp
    f = Fleet(tmp_path)
    f.central({"FIXTURE_API_KEY": "fixture-v1"})
    data = tmp_path / "hosts" / "hosta" / "Data"
    tracked = data / ".datacore" / "lib" / "credential_access.py"
    tracked.parent.mkdir(parents=True, exist_ok=True)
    tracked.write_text("# the version this machine's git checkout has\n")
    git = ["git", "-C", str(data), "-c", "user.email=t@t", "-c", "user.name=t"]
    sp.run(git + ["init", "-q"], check=True)
    sp.run(git + ["add", ".datacore/lib/credential_access.py"], check=True)
    sp.run(git + ["commit", "-qm", "base"], check=True)
    out = f.distribute()
    status = sp.run(git + ["status", "--porcelain", "--untracked-files=no", "--", ".datacore/lib"],
                    capture_output=True, text=True).stdout
    assert status == "", f"the delivery left the checkout modified:\n{status}\n{out.stdout[-800:]}"
    assert not (data / ".datacore" / "lib" / "cred_broker").exists(), (
        f"cred_broker should not be dropped untracked into a git-tracked checkout:\n{out.stdout[-800:]}"
    )
    assert "cred_broker:from-git" in out.stdout
    assert tracked.read_text() == "# the version this machine's git checkout has\n"
