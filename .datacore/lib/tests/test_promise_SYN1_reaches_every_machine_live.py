"""Real local Git transport and current sync caller; no network or internal mocks."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync
import pytest
import re
import shlex


def hourly_evidence(text):
    from datetime import datetime
    words=re.compile(r'gitsync|taskledger.*cycle|phase1_cycle|cos_sync|git_fleet_sync|fleet-sync|datacore_sync|/sync\b')
    for line in text.splitlines():
        if line.startswith('JOIN_INTERVAL='):
            try:
                if 0<float(line.split('=',1)[1])<=3600: return True
            except ValueError: pass
        if not words.search(line) or line.lstrip().startswith('#'): continue
        fields=line.split()
        if fields[0:1]==['@hourly']: return True
        if len(fields)>=6 and fields[1] in {'*','*/1'} and fields[2:5]==['*','*','*']: return True
        stamps=re.findall(r'\w{3} (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})',line)
        if len(stamps)>=2 and 0<(datetime.fromisoformat(stamps[0])-datetime.fromisoformat(stamps[1])).total_seconds()<=3600: return True
    return False


@pytest.mark.parametrize('listing,expected',[
    ('15 * * * * python3 gitsync.py',True),('15 0 * * * python3 gitsync.py',False),
    ('15 * 1 * * python3 gitsync.py',False),('15 * * 1 * python3 gitsync.py',False),
    ('# 15 * * * * python3 gitsync.py',False),('JOIN_INTERVAL=300',True),('JOIN_INTERVAL=7200',False),
    ('systemctl: not found\n15 * * * * python3 gitsync.py',True)])
def test_schedule_evidence_distinguishes_hourly_and_restricted_jobs(listing,expected):
    assert hourly_evidence(listing) is expected


def test_one_sync_cycle_delivers_changes_in_both_directions(tmp_path):
    i, a, b = pair(tmp_path)
    (a / "from-one.md").write_text("one")
    assert sync(i, a)["state"] in {"synced", "current"}
    assert sync(i, b)["state"] in {"synced", "current"}
    assert (b / "from-one.md").read_text() == "one"
    (b / "from-two.md").write_text("two")
    sync(i, b)
    sync(i, a)
    assert (a / "from-two.md").read_text() == "two"
    assert i.git(a, "rev-parse", "HEAD").stdout == i.git(b, "rev-parse", "HEAD").stdout
    third = i.root / "3-third"
    remote = i.git(a, "remote", "get-url", "origin").stdout.strip()
    i.git(i.root, "clone", "-q", remote, third)
    assert (third / "from-one.md").read_text() == "one"
    assert (third / "from-two.md").read_text() == "two"
    assert i.git(third, "rev-parse", "HEAD").stdout == i.git(a, "rev-parse", "HEAD").stdout


@pytest.mark.parametrize('origin', [0, 1, 2])
def test_note_and_task_from_each_existing_replica_arrive_in_one_cycle(tmp_path, origin):
    i, a, b = pair(tmp_path)
    third = i.root / '3-third'
    remote = i.git(a, 'remote', 'get-url', 'origin').stdout.strip()
    i.process(['git', 'clone', '-q', remote, third])
    for key, value in [('user.name','Third fixture'),('user.email','third@example.invalid'),('core.hooksPath','/dev/null')]:
        i.git(third,'config',key,value)
    copies = [a,b,third]
    source = copies[origin]
    (source / 'new-note.md').write_text(f'Written on replica {origin}')
    tid = i.add(source, f'Task from replica {origin}', writer=f'writer{origin}@fixture')
    sync(i,source)
    for copy in copies:
        if copy != source: sync(i,copy)
    for copy in copies:
        assert (copy / 'new-note.md').read_text() == f'Written on replica {origin}'
        assert tid in i.state(copy)[0]


@pytest.mark.production
def test_each_current_fleet_place_has_an_hourly_sync_schedule():
    import fleet_reach as F
    machines = F.agent_machines()
    assert machines, 'fleet roster unavailable: scheduled propagation not verified'
    problems = []
    mac="import plistlib,shutil,subprocess; from pathlib import Path; p=Path.home()/'Library/LaunchAgents/io.datacore.join.plist'; loaded=subprocess.run(['launchctl','list'],capture_output=True,text=True).stdout if shutil.which('launchctl') else ''; print('JOIN_INTERVAL='+str(plistlib.loads(p.read_bytes()).get('StartInterval',0))) if p.exists() and 'io.datacore.join' in loaded else None"
    for machine in machines:
        try:
            places=F.places(machine)
        except Exception as exc:
            problems.append(f'{machine}: schedule not verified ({type(exc).__name__})')
            continue
        for place in places:
            try:
                command=F.schedule_listing(place)+'; (systemctl --user list-timers --all --no-pager 2>/dev/null || true); (systemctl list-timers --all --no-pager 2>/dev/null || true); python3 -c '+shlex.quote(mac)
                result = F.run_at(place,command,timeout=40)
            except Exception as exc:
                problems.append(f'{machine}/{place.kind}: not verified ({type(exc).__name__})')
                continue
            if result.returncode not in {0,1} or not hourly_evidence(result.stdout):
                problems.append(f'{machine}/{place.kind}: hourly sync not verified (exit {result.returncode})')
    assert not problems, problems
