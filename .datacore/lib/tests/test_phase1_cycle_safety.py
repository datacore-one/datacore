"""Exercise the scheduled shell entrypoint with failing disposable stages."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

LIB = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('fail_stage,expected', [
    ('receive', ['transport']),
    ('ingest', ['transport', 'ingest']),
    ('publish', ['transport', 'ingest', 'transport']),
    ('project', ['transport', 'ingest', 'transport', 'project']),
    ('', ['transport', 'ingest', 'transport', 'project']),
])
def test_failure_never_reaches_a_dependent_write(tmp_path, fail_stage, expected):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    root = tmp_path / 'data'
    space = root / '9-test space'
    (space / '.datacore/events').mkdir(parents=True)
    (space / '.git').mkdir()
    (space / '.datacore/ledger-phase').write_text('1\n')
    source = space / 'next_actions.org'
    source.write_text('new edited content that only ingest can preserve\n')
    trace = tmp_path / 'trace'
    state = tmp_path / 'state'
    shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
    shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
    stub = '''import os,sys,json
from pathlib import Path
trace=Path(os.environ['AUDIT_TRACE'])
lines=trace.read_text().splitlines() if trace.exists() else []
name=Path(sys.argv[0]).stem
stage='transport' if name=='ledger_transport' else ('ingest' if name=='ledger_ingest_org' else 'project')
with trace.open('a') as f:f.write(json.dumps([stage,sys.argv[1:]])+'\\n')
fail=os.environ['AUDIT_FAIL']
actual='receive' if stage=='transport' and not lines else ('publish' if stage=='transport' else stage)
if actual==fail:sys.exit(17)
print('stage succeeded')
'''
    for name in ['ledger_transport', 'ledger_ingest_org', 'ledger_project_org']:
        (scripts / f'{name}.py').write_text(stub)
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state),
               DATACORE_PYTHON=sys.executable, AUDIT_TRACE=str(trace), AUDIT_FAIL=fail_stage)
    proc = subprocess.run(['bash', str(scripts / 'cycle.sh')], env=env,
                          capture_output=True, text=True, timeout=15)
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [entry[0] for entry in calls] == expected, proc.stdout + proc.stderr
    assert bool(proc.returncode) == bool(fail_stage)
    assert (state / 'phase1-cycle-status.txt').read_text().startswith('FAIL' if fail_stage else 'OK')
    assert source.read_text() == 'new edited content that only ingest can preserve\n'
    for stage, args in calls:
        if stage == 'transport':
            assert args[-1] == str(space), 'paths containing spaces remain one argument'


@pytest.mark.parametrize('reason,ok', [
    ('fetch failed (offline?)', True),
    ('fetch failed (offline?) -- git said: fatal: Could not read from remote repository.', True),
    ('push fetch failed (offline?) -- git said: fatal: unable to access', True),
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
    stub = '''import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).stem
if name == 'ledger_transport':
    print(json.dumps({"ok": False, "reason": os.environ['AUDIT_REASON'], "context": {}}))
    sys.exit(1)
print('stage succeeded')
'''
    for name in ['ledger_transport', 'ledger_ingest_org', 'ledger_project_org']:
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


def test_one_space_failing_ingest_does_not_stop_the_others_projecting(tmp_path):
    """2026-09-18: one duplicate :ID: in 5-plur left nightshift projecting
    NOTHING, for nine spaces, from 10:25Z until a human repaired it. The sweep
    already isolates per space and names the one that failed; the cycle threw
    the healthy spaces' projections away with it."""
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    root = tmp_path / 'data'
    for name in ('9-good', '8-bad'):
        space = root / name
        (space / '.datacore/events').mkdir(parents=True)
        (space / '.git').mkdir()
        (space / '.datacore/ledger-phase').write_text('1\n')
    state = tmp_path / 'state'
    shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
    shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
    (scripts / 'ledger_transport.py').write_text("print('converged')\n")
    # The sweep names the space it could not ingest, and exits non-zero.
    (scripts / 'ledger_ingest_org.py').write_text(
        "print('8-bad         FAILED: ValueError: duplicate Org IDs across files')\n"
        "print('9-good        new=0 closed=0 updated=0 known=3')\n"
        "print('imported 0 task(s) across 2 space(s); 1 space(s) failed')\n"
        "raise SystemExit(1)\n")
    (scripts / 'ledger_project_org.py').write_text(
        "import os, sys\n"
        "open(os.environ['AUDIT_TRACE'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "print('projected')\n")
    trace = tmp_path / 'projected'
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state),
               DATACORE_PYTHON=sys.executable, AUDIT_TRACE=str(trace))
    proc = subprocess.run(['bash', str(scripts / 'cycle.sh')], env=env,
                          capture_output=True, text=True, timeout=60)

    projected = trace.read_text() if trace.exists() else ''
    assert '9-good' in projected, f'the healthy space must still project: {proc.stdout}{proc.stderr}'
    assert '8-bad' not in projected, 'a space whose ingest failed must NOT be projected over'
    assert (state / 'phase1-cycle-status.txt').read_text().startswith('FAIL'), \
        'the cycle still fails: a space really is stuck and that has to stay visible'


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
    (space / '.datacore/ledger-phase').write_text('1\n')
    (root / '4-firm').symlink_to('3-firm')
    state = tmp_path / 'state'
    shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
    shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
    trace = tmp_path / 'trace'
    stub = ("import os, sys\n"
            "from pathlib import Path\n"
            "open(os.environ['AUDIT_TRACE'], 'a').write(Path(sys.argv[0]).stem + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "print('ok')\n")
    for name in ['ledger_transport', 'ledger_ingest_org', 'ledger_project_org']:
        (scripts / f'{name}.py').write_text(stub)
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state),
               DATACORE_PYTHON=sys.executable, AUDIT_TRACE=str(trace))
    proc = subprocess.run(['bash', str(scripts / 'cycle.sh')], env=env,
                          capture_output=True, text=True, timeout=60)
    calls = trace.read_text()
    assert '4-firm' not in calls, calls
    assert 'ledger_project_org --space 3-firm' in calls, calls
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_an_ingest_that_names_no_space_still_stops_everything(tmp_path):
    """Failing without naming a space means the sweep itself did not run, so
    nothing is known to be safe to project."""
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    root = tmp_path / 'data'
    space = root / '9-only'
    (space / '.datacore/events').mkdir(parents=True)
    (space / '.git').mkdir()
    (space / '.datacore/ledger-phase').write_text('1\n')
    state = tmp_path / 'state'
    shutil.copyfile(LIB / 'ledger_phase1_cycle.sh', scripts / 'cycle.sh')
    shutil.copyfile(LIB / 'runtime_shell.sh', scripts / 'runtime_shell.sh')
    (scripts / 'ledger_transport.py').write_text("print('converged')\n")
    (scripts / 'ledger_ingest_org.py').write_text("raise SystemExit(2)\n")
    trace = tmp_path / 'projected'
    (scripts / 'ledger_project_org.py').write_text(
        "import os, sys\nopen(os.environ['AUDIT_TRACE'], 'a').write('ran\\n')\n")
    env = dict(os.environ, DATACORE_ROOT=str(root), DATACORE_STATE=str(state),
               DATACORE_PYTHON=sys.executable, AUDIT_TRACE=str(trace))
    proc = subprocess.run(['bash', str(scripts / 'cycle.sh')], env=env,
                          capture_output=True, text=True, timeout=60)

    assert not trace.exists(), 'nothing may be projected when the sweep did not run'
    assert proc.returncode != 0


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
