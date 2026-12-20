"""Shared disposable identity fixtures; state isolation is in .datacore/conftest.py."""
import sys
from pathlib import Path

import pytest

# `lib` on the path once, instead of 96 of the 212 files doing it themselves and
# the rest relying on datacore-core.pth -- a file that exists on a developer
# machine and on no CI runner. That difference is why a test could pass here and
# fail there, or the reverse: test_missing_library_fails_open spent its whole
# life unable to make `tool_policy` absent because the .pth kept it importable.
# Stating the dependency here makes the suite say the same thing in both places.
LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

# The repair workflow and its shared integration fixture belong to chief-of-staff.
sys.path.append(str(LIB.parent / "modules/chief-of-staff/tests"))

# ONE UMASK FOR EVERY RUN. A host whose login umask is 002 (each user in a
# private group) creates the sandbox homes these tests build as group-writable,
# and the private-state check then refuses them ("private state ancestor
# permits unrelated writes"): the fresh-install promise (INS-2) was red on such
# a host and green everywhere else, for a reason no real install has (a real
# home is not group-writable). The suite says the same thing on every host.
import os  # noqa: E402
os.umask(0o022)


@pytest.fixture(autouse=True)
def _job_verify_never_files_into_the_live_inbox(tmp_path_factory, monkeypatch):
    """6 December: a test's made-up failing job was filed as a repair task in the live datacore inbox, and the
    uncommitted line stopped that space's sync. A test that wants a task file still sets its own."""
    jv = sys.modules.get("job_verify")
    if jv is not None and hasattr(jv, "TASK_FILE"):
        monkeypatch.setattr(jv, "TASK_FILE", str(tmp_path_factory.getbasetemp() / "no-space" / "org" / "next_actions.org"))


@pytest.fixture(autouse=True)
def _taskrun_never_reads_this_machines_pause(tmp_path_factory, monkeypatch):
    """taskrun asks the owner's pause before every run (13 December): a test reads a scratch control folder, never
    this machine's, so a snooze or pause the owner set here cannot turn the suite red (review, round 3)."""
    tr = sys.modules.get("taskrun")
    if tr is not None and hasattr(tr, "POLICIES"):
        monkeypatch.setattr(tr, "POLICIES", tmp_path_factory.getbasetemp() / "no-cos" / "policies.yaml")


@pytest.fixture(autouse=True)
def _executor_registry_restored(monkeypatch):
    """A test that registers an executor (the delegation drill's local one) or
    selects one through $DATACORE_EXECUTOR leaves both as it found them. Left
    behind, the drill's adapter showed up in test_executors' registry check
    when it ran later in the same process."""
    # Touching it makes monkeypatch put back whatever was there before the test.
    monkeypatch.delenv("DATACORE_EXECUTOR", raising=False)
    yield
    # Not imported here: importing executors before a scratch fleet redirects
    # DATACORE_ROOT binds the ledger stack to the real install. Only adapters
    # defined outside the executors package (a test's or the drill's) go.
    base = sys.modules.get("executors.base")
    if base is not None:
        for name, cls in list(base._REGISTRY.items()):
            if not cls.__module__.startswith("executors"):
                del base._REGISTRY[name]


# ── promise gate (evals first) ───────────────────────────────────────────────
# A red-by-design promise eval is collected only by the scoreboard
# (PROMISE_EVALS_ALL=1); ordinary runs collect it once its promise is green in
# the committed baseline, so a regression then fails here. See promise_gate.py.
def pytest_ignore_collect(collection_path, config):
    import importlib.util as _ilu
    from pathlib import Path as _P
    try:
        _root = _P(__file__).resolve().parents[3]
    except IndexError:
        _root = _P('/nonexistent')
    _gate = _root / ".datacore" / "lib" / "promise_gate.py"
    if not _gate.exists():
        return None if "test_promise_" not in _P(str(collection_path)).name else True
    _spec = _ilu.spec_from_file_location("promise_gate", _gate)
    _m = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_m)
    return True if _m.should_ignore(_P(str(collection_path))) else None


@pytest.fixture(autouse=True)
def _the_runner_never_reads_this_machines_morning(tmp_path_factory, monkeypatch):
    """taskrun holds off while the chief of staff's morning run is in progress on the machine (16 December 2026).
    Run on the box during the morning, every runner test would stop there: point it at an empty folder."""
    try:
        import taskrun
    except Exception:  # noqa: BLE001 -- a suite that cannot import it has no runner to protect
        return
    here = tmp_path_factory.mktemp("no-morning")
    monkeypatch.setattr(taskrun, "MORNING_RUN", here / "morning-run.json")
    monkeypatch.setattr(taskrun, "MORNING_LOCK", here / "morning-run.lock")
