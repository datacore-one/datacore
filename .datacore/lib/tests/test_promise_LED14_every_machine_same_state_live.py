"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import shutil
from _promise_live import Install
from _promise_history import archived_judge, migration


def test_archived_receipts_agree_across_policies_without_private_hub_state(tmp_path):
    archived_judge(tmp_path, "LED14")


def test_actual_migration_of_historical_replicas_preserves_decided_state(tmp_path):
    migration(tmp_path, "replicas")


def test_same_history_replays_identically_across_processes_and_file_order(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("2-two")
    tid = i.add(a)
    i.ledger(a, "set", tid, "title=Changed", "priority=A", writer="other@fixture")
    i.run([a])
    (b / "ledger").mkdir()
    paths = sorted((a / "ledger").glob("*.jsonl"))
    assert len(paths) >= 2
    for path in reversed(paths):
        shutil.copyfile(path, b / "ledger" / path.name)
    shutil.copytree(a / "log", b / "log")
    assert i.state(a) == i.state(b)
    assert sorted(i.records(a), key=lambda e: e["id"]) == sorted(
        i.records(b), key=lambda e: e["id"]
    )
    assert i.ledger(a, "print").stdout == i.ledger(b, "print").stdout


def test_replay_diagnostics_and_receipts_ignore_local_policy_identity_and_clock(tmp_path):
    import json
    a=Install(tmp_path/'a'); b=Install(tmp_path/'b')
    sa=a.repo(); sb=b.repo()
    tid=a.add(sa)
    a.ledger(sa,'claim',tid,writer='miles@fixture')
    a.ledger(sa,'set',tid,'state=DONE',writer='miles@fixture',check=False)
    for folder in ('ledger','log'):
        if (sa/folder).exists(): shutil.copytree(sa/folder,sb/folder)
    for installation,actor in ((a,'owner'),(b,'other')):
        reg=installation.root/'.datacore/registry'; reg.mkdir()
        (reg/'principals.yaml').write_text(f'principals:\n  {actor}: {{kind: human, decision: final}}\n')
        cfg=installation.root/'.datacore/config'; cfg.mkdir()
        (cfg/'approvals_policy.yaml').write_text(f'version: 1\napprover: {actor}\ncosign_effects: []\n')
    source="""from pathlib import Path
import sys,json,taskledger as L
s=Path(sys.argv[1]); ledger=L.Ledger(s,'observer@fixture',clock=lambda:sys.argv[2])
state,problems,snapshot=L.state_with_snapshot(s)
print(json.dumps({'state':L.state_of(s),'check':L.check(s),'fingerprint':L.tip_fingerprint(s)},sort_keys=True))
"""
    left=a.py(source,sa,'2020-01-01T00:00:00+00:00').stdout
    right=b.py(source,sb,'2040-01-01T00:00:00+00:00').stdout
    assert json.loads(left)==json.loads(right)
    assert 'own work' in left, 'refused completion diagnostic was lost'


def test_concurrent_equal_clock_updates_converge_through_actual_sync(tmp_path):
    import json
    from _promise_sync import pair, sync

    i, a, b = pair(tmp_path)
    tid = i.add(a)
    sync(i, a)
    sync(i, b)
    i.ledger(a, "set", tid, "title=Alpha", writer="alpha@fixture")
    i.ledger(b, "set", tid, "title=Beta", writer="beta@fixture")
    alpha = json.loads((a / "ledger/alpha@fixture.jsonl").read_text().splitlines()[-1])
    beta = json.loads((b / "ledger/beta@fixture.jsonl").read_text().splitlines()[-1])
    assert alpha["lc"] == beta["lc"], "fixture did not create concurrent logical clocks"
    sync(i, a)
    sync(i, b)
    sync(i, a)
    assert i.state(a) == i.state(b)
    assert i.state(a)[0][tid]["title"] == "Beta"
    assert i.ledger(a, "print").stdout == i.ledger(b, "print").stdout
