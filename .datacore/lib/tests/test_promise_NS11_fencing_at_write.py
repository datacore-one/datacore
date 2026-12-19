"""A stale process cannot publish after another worker takes over."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install
from _promise_arch import observe


def test_released_worker_cannot_write_after_other_process_takes_over(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    i.ledger(s, "claim", tid, writer="miles@old")
    i.ledger(s, "release", tid, writer="miles@old")
    i.ledger(s, "claim", tid, writer="miles@new")
    before = i.state(s)[0][tid]
    assert before["holder"] == "miles@new"
    old = observe(
        i,
        "import taskledger as L; result=L.main(['--space',sys.argv[1],'--writer','miles@old','set',sys.argv[2],'state=DONE'])",
        s,
        tid,
    )
    after = i.state(s)[0][tid]
    assert old["result"] != 0 and after["state"] != "DONE", (
        "stale worker published after handover"
    )
    assert after["holder"] == "miles@new"


def test_claimed_publication_reaches_storage_fence_validation(tmp_path):
    # Missing-wiring witness only. A persistent lease/storage binding contract
    # is still needed for a true expiry/restart publication test.
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    i.ledger(s, "claim", tid, writer="miles@current")
    written = observe(i, "import taskledger as L; result=L.main(['--space',sys.argv[1],"
                      "'--writer','miles@current','set',sys.argv[2],'title=Published result'])", s, tid)
    assert written['result'] == 0 and i.state(s)[0][tid]['title'] == 'Published result'
    assert ['algos/scheduler.py', 'validate_write'] in written['calls'], (
        'claimed publication never validates its fencing lease at the storage boundary', written)


def test_lease_component_expires_and_higher_fence_rejects_old_holder(tmp_path):
    i = Install(tmp_path)
    p = i.py(
        "from algos.scheduler import LeaseTable; t=LeaseTable(); "
        "old=t.acquire('work',holder='old',now=0,ttl=2); "
        "assert t.acquire('work',holder='new',now=1,ttl=2) is None; "
        "assert not t.validate_write('work',holder='old',fencing_token=old.fencing_token,now=2); "
        "new=t.acquire('work',holder='new',now=2,ttl=2); "
        "assert new.fencing_token>old.fencing_token; "
        "assert not t.validate_write('work',holder='old',fencing_token=old.fencing_token,now=3); "
        "assert t.validate_write('work',holder='new',fencing_token=new.fencing_token,now=3); print('fenced')"
    )
    assert p.stdout.strip() == "fenced"
