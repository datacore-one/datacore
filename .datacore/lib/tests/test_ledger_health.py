"""Runtime health must account for every discovered task-ledger space and every uncertainty.

ledger_health.check judges each space whose marker says `taskledger` by the task ledger's one check
(taskledger.check). Ported from the old ledger's version (signatures, witnesses and the old verifier went with it
on 6 December 2026).
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import ledger_health as health
import taskledger


def space(root, name, writer='fixture@box'):
    target = root / name
    (target / '.datacore').mkdir(parents=True, exist_ok=True)
    (target / '.datacore/config.yaml').write_text('space:\n  name: fixture\n  type: team\n')
    (target / taskledger.MARKER).write_text('taskledger\n')
    taskledger.Ledger(target, writer).add('Synthetic')
    return target


def test_all_supported_space_locations_are_verified(tmp_path):
    for name in ('.', '12-legacy', 'named', 'group/nested'):
        space(tmp_path, name)
    (tmp_path / '12-legacy/.datacore/config.yaml').unlink()
    (tmp_path / '12-legacy/org').mkdir()  # an unmarked (legacy) space is found by its artefacts (spaces.py)
    result = health.check(tmp_path)
    assert result['ok'] is True and result['spaces_verified'] == 4


def test_corrupt_chain_is_reported_without_its_private_contents(tmp_path):
    root = space(tmp_path, '0-fixture')
    taskledger.Ledger(root, 'fixture@box').add('second')
    path = root / 'ledger/fixture@box.jsonl'
    path.write_text(path.read_text().replace('Synthetic', 'PRIVATE FIXTURE ONLY'))
    result = health.check(tmp_path)
    assert result['ok'] is False and result['spaces_broken'] == 1
    assert 'PRIVATE FIXTURE' not in json.dumps(result)


def test_a_broken_log_beside_the_ledger_is_a_broken_space(tmp_path):
    root = space(tmp_path, '0-fixture')
    log = taskledger.Log(root, 'fixture@box')
    log.write('metric.attest', {'metric': 'x'})
    log.write('metric.attest', {'metric': 'y'})
    (path,) = (root / 'log/fixture@box').glob('*.jsonl')
    path.write_text(path.read_text().replace('"x"', '"z"'))
    assert health.check(tmp_path)['spaces_broken'] == 1


def test_one_unverifiable_space_prevents_success(tmp_path, monkeypatch):
    good, other = space(tmp_path, '0-good'), space(tmp_path, '1-other')
    original = taskledger.check

    def fail(path):
        if Path(path).resolve() == other.resolve():
            raise PermissionError('private diagnostics')
        return original(path)
    monkeypatch.setattr(taskledger, 'check', fail)
    result = health.check(tmp_path)
    assert result['ok'] is None and result['spaces_verified'] == 1 and result['spaces_unverified'] == 1
    assert 'private diagnostics' not in json.dumps(result)


def test_a_space_not_on_the_task_ledger_is_not_counted(tmp_path):
    space(tmp_path, '0-switched')
    old = tmp_path / '1-old'
    (old / '.datacore/events').mkdir(parents=True)
    (old / '.datacore/config.yaml').write_text('space:\n  name: old\n  type: team\n')
    result = health.check(tmp_path)
    assert result['ok'] is True and result['spaces_verified'] == 1


@pytest.mark.parametrize('kind', ['invalid-marker', 'not-absolute'])
def test_incomplete_discovery_refuses_success(tmp_path, kind):
    root = space(tmp_path, '0-fixture')
    if kind == 'invalid-marker':
        (root / '.datacore/config.yaml').write_text('space: [wrong]\n')
        assert health.check(tmp_path)['ok'] is None
    else:
        assert health.check(Path('relative/root'))['reason'] == 'discovery-unverified'


def test_no_ledger_is_not_a_health_pass(tmp_path):
    assert health.check(tmp_path)['ok'] is None


def test_a_warning_this_week_is_reported_and_stops_nothing(tmp_path):
    root = space(tmp_path, '0-fixture')
    taskledger.Log(root, 'fixture@box').write('warning', {'text': 'the old ledger was written after the switch'})
    rows = []
    result = health.check(tmp_path, per_space=rows)
    assert result['ok'] is True
    assert rows == [('0-fixture', 'ok; 1 warning this week: the old ledger was written after the switch')]


def test_installed_cli_ignores_ambient_python_startup_and_working_directory(tmp_path):
    space(tmp_path, 'named')
    startup = tmp_path / 'startup'
    startup.mkdir()
    marker = tmp_path / 'startup-ran'
    (startup / 'sitecustomize.py').write_text(f'open({str(marker)!r}, "w").write("unexpected")\n')
    result = subprocess.run(
        [sys.executable, '-I', str(Path(health.__file__).resolve()), '--root', str(tmp_path)],
        cwd=startup, env={**os.environ, 'PYTHONPATH': str(startup)},
        text=True, capture_output=True, timeout=15, check=True)
    assert json.loads(result.stdout)['ok'] is True
    assert not marker.exists()


def test_a_spent_time_budget_reports_the_rest_unverified_never_ok(tmp_path, monkeypatch):
    """datacore_status runs this check inside the 30 s MCP limit (promise MOD-7). Spaces it has no time left
    for are unverified -- never verified -- and the reason says why."""
    for name in ('0-a', '1-b', '2-c'):
        space(tmp_path, name)
    now = [0.0]
    monkeypatch.setattr(health.time, 'monotonic', lambda: now[0])
    original = taskledger.check

    def slow_check(path):        # each space costs 100 s of the budget
        problems = original(path)
        now[0] += 100.0
        return problems
    monkeypatch.setattr(taskledger, 'check', slow_check)
    result = health.check(tmp_path, budget_s=10)
    assert result['ok'] is None and result['spaces_broken'] == 0
    assert result['spaces_verified'] == 1 and result['spaces_unverified'] == 2
    assert result['reason'] == 'time-budget'


def test_no_budget_given_checks_everything(tmp_path):
    for name in ('0-a', '1-b'):
        space(tmp_path, name)
    assert health.check(tmp_path)['spaces_verified'] == 2
