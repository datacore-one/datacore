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


@pytest.fixture
def briefing_principals(tmp_path, monkeypatch):
    """Exercise real policy checks with declared, disposable identities."""
    import actor_identity
    import ledger.policy
    registry = tmp_path / "principals.yaml"
    registry.write_text("principals:\n  human: {kind: human}\n  worker: {kind: agent}\n  agent: {kind: agent}\n  t: {kind: agent}\n")
    policy = tmp_path / "approvals.yaml"
    policy.write_text("version: 1\napprover: human\ncosign_effects: [email.send, payment, prod.deploy]\nprincipals:\n  worker: {}\n  agent: {}\n  t: {}\n")
    monkeypatch.setattr(actor_identity, "PRINCIPALS", registry)
    monkeypatch.setattr(ledger.policy, "DEFAULT_POLICY_PATH", policy)


@pytest.fixture
def install_roster(tmp_path_factory, monkeypatch):
    """A declared install roster for drill tests that delegate as named agents.

    `DelegationDrill.delegation_space` enrols THIS install's principals and
    their `may_delegate_to` from the gitignored `registry/principals.yaml` and
    `config/approvals_policy.local.yaml` (`delegation_drill._install_roster`).
    Tests that delegate as `winston` and dispatch as `miles` therefore passed
    only on a host whose private registry happens to declare those names, and
    failed everywhere else -- every CI checkout -- with "unregistered writer
    'winston'". They test the claim loop, not this installation, so they get a
    scratch registry and policy of their own and say the same thing anywhere.
    """
    import delegation_drill
    d = tmp_path_factory.mktemp("install-roster")
    registry = d / "principals.yaml"
    registry.write_text(
        "principals:\n"
        "  gregor: {kind: human, writes_as: [gregor-laptop]}\n"
        "  winston: {kind: agent, writes_as: [winston, bridge]}\n"
        "  miles: {kind: agent, writes_as: [miles, nightshift]}\n")
    policy = d / "approvals_policy.yaml"
    policy.write_text(
        "version: 1\napprover: human\ncosign_effects: [email.send, payment, prod.deploy]\n"
        "principals:\n"
        "  gregor: {}\n"
        "  winston: {may_delegate_to: [miles]}\n"
        "  miles: {may_delegate_to: [winston]}\n")
    monkeypatch.setattr(delegation_drill, "_INSTALL_PRINCIPALS", registry)
    monkeypatch.setattr(delegation_drill, "_INSTALL_POLICY", policy)
    return registry, policy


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
