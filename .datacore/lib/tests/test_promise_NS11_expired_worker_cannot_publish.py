"""NS-11: real persisted authority refuses expired/stale saved-result writes.

Each worker is a fresh OS process. Only the executor and the documented clock
input are controlled; lease persistence, final validation and publication are real.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


def acquire(i, space, holder, now, ttl=10, task="work"):
    p = i.py("""import json,sys
from dataclasses import asdict
from result_publish import LeaseAuthority
lease=LeaseAuthority(sys.argv[1]).acquire(sys.argv[2],holder=sys.argv[3],now=float(sys.argv[4]),ttl=float(sys.argv[5]))
print(json.dumps(asdict(lease) if lease else None))
""", space, task, holder, now, ttl)
    return json.loads(p.stdout)


def publish(i, space, lease, now, text, task="work"):
    p = i.py("""import json,sys
from result_publish import LeaseAuthority,FencedPublishError
try:
    LeaseAuthority(sys.argv[1]).publish_bytes(sys.argv[2],'saved.md',sys.argv[6].encode(),
        holder=sys.argv[3],fencing_token=int(sys.argv[4]),now=float(sys.argv[5]))
except FencedPublishError as exc:
    print(json.dumps({'published':False,'reason':exc.reason}))
else:
    print(json.dumps({'published':True}))
""", space, task, lease["holder"], lease["fencing_token"], now, text)
    return json.loads(p.stdout)


def test_expiry_takeover_and_restart_preserve_new_workers_bytes(tmp_path):
    i = Install(tmp_path)
    space = i.repo()
    old = acquire(i, space, "old", 100)
    assert old["expires_at"] == 110
    assert publish(i, space, old, 109, "old current")["published"]
    assert (space / "saved.md").read_bytes() == b"old current"
    assert acquire(i, space, "new", 109) is None
    assert not publish(i, space, old, 110, "expired")["published"]
    assert (space / "saved.md").read_bytes() == b"old current"
    new = acquire(i, space, "new", 110)
    assert new["fencing_token"] > old["fencing_token"]
    assert publish(i, space, new, 111, "new current")["published"]
    for now in (111, 119):
        assert not publish(i, space, old, now, "stale overwrite")["published"]
        assert (space / "saved.md").read_bytes() == b"new current"
        assert not list(space.glob("*.staged"))
    assert publish(i, space, new, 119, "new again")["published"]
    assert (space / "saved.md").read_bytes() == b"new again"


@pytest.mark.parametrize("invalid", ["holder", "fence", "task", "corrupt"])
def test_refusal_keeps_existing_result_bytes(tmp_path, invalid):
    i = Install(tmp_path)
    space = i.repo()
    lease = acquire(i, space, "current", 100)
    assert publish(i, space, lease, 101, "preserve me")["published"]
    task = "work"
    if invalid == "holder":
        lease["holder"] = "other"
    elif invalid == "fence":
        lease["fencing_token"] += 1
    elif invalid == "task":
        task = "unleased"
    else:
        i.py("from result_publish import LeaseAuthority; import sys; "
             "LeaseAuthority(sys.argv[1]).state_path.write_text('{broken')", space)
    assert not publish(i, space, lease, 102, "overwrite", task=task)["published"]
    assert (space / "saved.md").read_bytes() == b"preserve me"
    assert not list(space.glob("*.staged"))


def test_takeover_after_payload_staging_is_checked_at_final_write(tmp_path):
    i = Install(tmp_path)
    space = i.repo()
    old = acquire(i, space, "old", 100)
    # Interpose only the staging fsync to schedule a real second process between
    # staging and commit. The authority's lock, validation and replace run intact.
    result = i.py("""import json,os,subprocess,sys
from result_publish import LeaseAuthority,FencedPublishError
space=sys.argv[1]; original=os.fsync; takeover=[]
def after_stage(fd):
    original(fd)
    if takeover: return
    takeover.append(True)
    child=""" + repr("""import sys
from result_publish import LeaseAuthority
a=LeaseAuthority(sys.argv[1]); lease=a.acquire('work',holder='new',now=110,ttl=10)
assert lease.fencing_token>int(sys.argv[2])
a.publish_bytes('work','saved.md',b'new winner',holder=lease.holder,fencing_token=lease.fencing_token,now=111)
""") + """
    subprocess.run([sys.executable,'-c',child,space,sys.argv[2]],check=True)
os.fsync=after_stage
try:
    LeaseAuthority(space).publish_bytes('work','saved.md',b'old late',holder='old',fencing_token=int(sys.argv[2]),now=111)
except FencedPublishError:
    print('fenced')
else:
    print('overwritten')
""", space, old["fencing_token"])
    assert result.stdout.strip() == "fenced", result.stdout
    assert (space / "saved.md").read_bytes() == b"new winner"
    assert not list(space.glob("*.staged"))


@pytest.mark.parametrize("takeover", [False, True])
def test_runner_publishes_before_review_and_holds_a_fenced_result(tmp_path, takeover):
    i = Install(tmp_path)
    space = i.repo()
    tid = i.add(space, properties={"DONE_WHEN": "saved report", "RESULT_PATH": "saved.md"})
    result = i.py("""import json,os,subprocess,sys
from pathlib import Path
import taskledger as L,taskrun as R
space=Path(sys.argv[1]); tid=sys.argv[2]; takeover=json.loads(sys.argv[3])
os.environ['DATACORE_PUBLICATION_NOW']='100'
def execute(task,plan_only,timeout):
    assert not plan_only
    lease=task['publication_lease']
    (space/'result.txt').write_text('acceptance passed')
    assert L.state_of(space)[0][tid]['state']!='REVIEW'
    if takeover:
        child=""" + repr("""import sys
from result_publish import LeaseAuthority
a=LeaseAuthority(sys.argv[1]); lease=a.acquire(sys.argv[2],holder='miles@new',now=float(sys.argv[3]),ttl=60)
assert lease.fencing_token>int(sys.argv[4])
a.publish_bytes(sys.argv[2],'saved.md',b'new winner',holder=lease.holder,fencing_token=lease.fencing_token,now=float(sys.argv[3]))
""") + """
        subprocess.run([sys.executable,'-c',child,str(space),tid,str(lease['expires_at']),str(lease['fencing_token'])],check=True)
        os.environ['DATACORE_PUBLICATION_NOW']=str(lease['expires_at'])
    return 'finished','runner saved output'
out=R.run([space],'miles@old',execute,people=lambda a:a=='owner',online=False,
          sync=lambda s:True,limit=1)
print('RESULT='+json.dumps(out))
""", space, tid, json.dumps(takeover))
    run = json.loads(next(line[7:] for line in result.stdout.splitlines() if line.startswith("RESULT=")))
    items = run["tasks"]
    assert len(items) == 1, run
    task = i.state(space)[0][tid]
    if takeover:
        assert items[0]["outcome"] == "held", run
        assert "publication lease fenced" in items[0]["why"]
        assert task["state"] != "REVIEW"
        assert (space / "saved.md").read_bytes() == b"new winner"
    else:
        assert items[0]["outcome"] == "review", run
        assert task["state"] == "REVIEW"
        assert (space / "saved.md").read_bytes() == b"runner saved output"


def test_authority_stays_exclusive_through_the_actual_replace(tmp_path):
    i = Install(tmp_path)
    space = i.repo()
    lease = acquire(i, space, "old", 100)
    result = i.py("""import os,subprocess,sys
from pathlib import Path
from result_publish import LeaseAuthority
auth=LeaseAuthority(sys.argv[1]); original=os.replace; observed=[]
def replace(source,destination):
    if Path(destination).name=='saved.md':
        # A separate process/open file description: a second process cannot
        # acquire authority while the validated writer is replacing bytes.
        child=""" + repr("""import fcntl,sys
with open(sys.argv[1],'a+') as handle:
    try: fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError: print('exclusive')
    else: print('unlocked')
""") + """
        p=subprocess.run([sys.executable,'-c',child,str(auth.lock_path)],capture_output=True,text=True,check=True)
        observed.append(p.stdout.strip())
    return original(source,destination)
os.replace=replace
auth.publish_bytes('work','saved.md',b'old valid',holder='old',fencing_token=int(sys.argv[2]),now=109)
assert observed==['exclusive'],observed
print('exclusive through replace')
""", space, lease["fencing_token"])
    assert result.stdout.strip() == "exclusive through replace"
    assert (space / "saved.md").read_bytes() == b"old valid"
    new = acquire(i, space, "new", 110)
    assert new["fencing_token"] > lease["fencing_token"]
    assert publish(i, space, new, 111, "new winner")["published"]
    assert (space / "saved.md").read_bytes() == b"new winner"
