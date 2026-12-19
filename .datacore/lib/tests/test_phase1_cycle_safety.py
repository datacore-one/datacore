"""Exercise the scheduled shell entrypoint with failing disposable stages."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

LIB = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('reason,ok', [
    ('fetch failed (offline?)', True),
    ('auth denied (key rejected — check the key, or a VPN/exit node)', False),
    ('remote repo missing', False),
])
def test_an_asleep_laptop_is_not_a_failed_cycle(tmp_path, reason, ok):
    """The mac is a laptop. Its 02:53Z cycle on 2026-09-18 met a sleeping
    network -- two fetches timed out against the Gitea host -- wrote FAIL, and
    alerted about a machine that was asleep. ledger_transport already says
    offline is a condition and denied is a fault; this caller now reads it."""
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    root = tmp_path / 'data'
    space = root / '9-test'
    (space / '.datacore/events').mkdir(parents=True)
    (space / '.git').mkdir()
    (space / '.datacore/ledger-phase').write_text('1\n')
    state = tmp_path / 'state'
    shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
    shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
    stub = '''import os, sys
from pathlib import Path
name = Path(sys.argv[0]).stem
if name == 'gitsync':
    reason = os.environ['AUDIT_REASON']
    if 'offline' in reason:
        print(f"OFFLINE 9-test: {reason}")
        sys.exit(1)
    print(f"BLOCKED 9-test: {reason}")
    sys.exit(1)
print('stage succeeded')
'''
    for name in ['gitsync', 'ledger_ingest_org', 'ledger_project_org']:
        (scripts / f'{name}.py').write_text(stub)
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state),
               DATACORE_PYTHON=sys.executable, AUDIT_REASON=reason)
    proc = subprocess.run(['bash', str(scripts / 'cycle.sh')], env=env,
                          capture_output=True, text=True, timeout=30)

    status = (state / 'phase1-cycle-status.txt').read_text()
    assert status.startswith('OK' if ok else 'FAIL'), proc.stdout + proc.stderr
    assert (proc.returncode == 0) is ok
    if ok:
        assert 'offline' in proc.stdout, 'an offline cycle still says so out loud'


def test_an_alias_link_to_a_space_is_not_a_second_space(tmp_path):
    """Tris's root carries `4-firm -> 3-firm`, a link left by a rename. The
    cycle listed it as a space and the projector rightly refused a link
    ("space must be an existing directory"), so every hourly cycle ended FAIL
    with nothing stuck (26 times on hermes, then in his pod). The link's
    target is converged and projected once, under its own name."""
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    root = tmp_path / 'data'
    space = root / '3-firm'
    (space / '.datacore/events').mkdir(parents=True)
    (space / '.git').mkdir()
    (space / '.datacore/ledger-phase').write_text('taskledger\n')
    (root / '4-firm').symlink_to('3-firm')
    state = tmp_path / 'state'
    shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
    shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
    trace = tmp_path / 'trace'
    stub = ("import os, sys\n"
            "from pathlib import Path\n"
            "open(os.environ['AUDIT_TRACE'], 'a').write(Path(sys.argv[0]).stem + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "print('ok')\n")
    for name in ['taskledger', 'gitsync', 'ledger_project_org']:
        (scripts / f'{name}.py').write_text(stub)
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state),
               DATACORE_PYTHON=sys.executable, AUDIT_TRACE=str(trace))
    proc = subprocess.run(['bash', str(scripts / 'cycle.sh')], env=env,
                          capture_output=True, text=True, timeout=60)
    calls = trace.read_text()
    assert '4-firm' not in calls, calls
    assert 'ledger_project_org --space 3-firm' in calls, calls
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _bare_cycle(tmp_path):
    """The cycle script with a stub interpreter that records that it ran."""
    scripts = tmp_path / 'scripts'; scripts.mkdir()
    root = tmp_path / 'data'; (root).mkdir()
    state = tmp_path / 'state'; state.mkdir()
    shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
    shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state),
               DATACORE_PYTHON=sys.executable)
    return scripts / 'cycle.sh', state, env


def test_a_second_cycle_leaves_a_running_one_alone(tmp_path):
    """Two callers run this on a laptop now -- the hourly schedule and the join
    that fires on wake -- and ingest has no lock of its own. Losing the race is
    not a failure: the other cycle is doing this work."""
    script, state, env = _bare_cycle(tmp_path)
    lock = state / 'phase1-cycle.lock'; lock.mkdir()
    (lock / 'pid').write_text(str(os.getpid()))          # a process that IS alive
    proc = subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0
    assert 'another phase-1 cycle is running' in proc.stdout
    assert lock.exists(), 'a live owner\'s lock must not be taken from it'


def test_a_lock_left_by_a_killed_cycle_does_not_block_the_next(tmp_path):
    """A lock whose process is gone is broken, not honoured -- otherwise one
    kill -9 stops every cycle on the machine until somebody notices."""
    script, state, env = _bare_cycle(tmp_path)
    lock = state / 'phase1-cycle.lock'; lock.mkdir()
    (lock / 'pid').write_text('999999')                  # nobody
    proc = subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True, timeout=60)
    assert 'breaking a stale cycle lock' in proc.stdout
    assert not lock.exists(), 'the lock must be released when the cycle ends'


def test_one_space_failing_its_sync_does_not_stop_the_others(tmp_path):
    """The failed space is named and not printed; the others sync and print; the cycle still ends FAIL."""
    script, state, env = _bare_cycle(tmp_path)
    for name in ('1-bad', '2-good'):
        (tmp_path / 'data' / name / '.datacore').mkdir(parents=True)
        (tmp_path / 'data' / name / '.git').mkdir()
        (tmp_path / 'data' / name / '.datacore/ledger-phase').write_text('taskledger\n')
    (script.parent / 'taskledger.py').write_text(
        "import sys\nbad = any('1-bad' in a for a in sys.argv)\nprint('refused: not on main' if bad else 'ok')\nsys.exit(bad)\n")
    (script.parent / 'ledger_project_org.py').write_text("import sys\nprint('printed', sys.argv[-1])\n")
    proc = subprocess.run(['bash', str(script)], env=env, capture_output=True, text=True, timeout=60)
    assert 'printed 2-good' in proc.stdout and 'printed 1-bad' not in proc.stdout, proc.stdout + proc.stderr
    assert 'sync 1-bad: FAILED (task ledger): refused: not on main' in proc.stdout
    status = (state / 'phase1-cycle-status.txt').read_text()
    assert proc.returncode == 1 and status.startswith('FAIL') and '1-bad' in status


def test_repeat_offline_and_unreachable_read_sync_attention(tmp_path):
    """Repeat gitsync runs suppress stdout; cycle reads sync-attention.txt for both OFFLINE and UNREACHABLE."""
    for kind, expect_ok in [('OFFLINE', True), ('UNREACHABLE', False)]:
        sub = tmp_path / kind.lower()
        scripts = sub / 'scripts'; scripts.mkdir(parents=True)
        root = sub / 'data'; space = root / '9-test'
        (space / '.datacore/events').mkdir(parents=True)
        (space / '.git').mkdir()
        (space / '.datacore/ledger-phase').write_text('1\n')
        state = sub / 'state'; state.mkdir()
        (state / 'sync-attention.txt').write_text(f'{kind} 9-test: repeated condition\n')
        shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
        shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
        (scripts / 'gitsync.py').write_text(
            "import sys\nprint('NOTE 9-test: side branch')\nsys.exit(1)\n" if expect_ok else "import sys\nsys.exit(1)\n"
        )
        for name in ('ledger_ingest_org', 'ledger_project_org'):
            (scripts / f'{name}.py').write_text("print('ok')\n")
        env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state), DATACORE_PYTHON=sys.executable)
        proc = subprocess.run(['bash', str(scripts / 'cycle.sh')], env=env, capture_output=True, text=True, timeout=30)
        assert (proc.returncode == 0) is expect_ok, proc.stdout + proc.stderr
        if expect_ok:
            assert 'offline' in proc.stdout
        else:
            assert 'UNREACHABLE 9-test: repeated condition' in proc.stdout
