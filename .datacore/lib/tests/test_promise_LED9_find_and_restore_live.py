"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest


def test_missing_writer_history_is_recovered_from_other_checkout(tmp_path):
    from _promise_sync import pair, sync

    i, a, b = pair(tmp_path)
    tid = i.add(a)
    sync(i, a)
    sync(i, b)
    path = next((b / "ledger").glob("*.jsonl"))
    original = path.read_bytes()
    path.unlink()
    sync(i, b)
    assert path.exists() and path.read_bytes() == original, (
        "sync did not restore missing history"
    )
    assert tid in i.state(b)[0]


@pytest.mark.parametrize("location", ["origin-only", "parked-branch", "remote-parked-branch", "unreachable-commit"])
def test_recovery_finds_history_in_each_retained_location(tmp_path, location):
    from _promise_sync import pair, sync

    i, a, b = pair(tmp_path)
    if location != "origin-only":
        i.git(a, "checkout", "-qb", "saved-history")
    tid = i.add(a, "Preserve this historical task")
    i.git(a, "add", "ledger")
    i.git(a, "commit", "-qm", "historical record", "--", "ledger")
    recorded = {p.name: p.read_bytes() for p in (a / "ledger").glob("*.jsonl")}
    if location == "origin-only":
        i.git(a, "push")
        target = b
    elif location == 'remote-parked-branch':
        i.git(a,'push','origin','saved-history')
        target=b
        assert not i.git(b,'branch','--list','saved-history').stdout.strip()
    else:
        i.git(a, "checkout", "main")
        if location == "unreachable-commit":
            # Only a synthetic fixture branch is removed; the commit remains in its reflog.
            i.git(a, "branch", "-D", "saved-history")
        target = a
    i.ledger(target, "cycle", check=False)
    recovered, problems = i.state(target)
    assert tid in recovered, f"recovery missed {location}: {problems}"
    assert {p.name: p.read_bytes() for p in (target / "ledger").glob("*.jsonl")} == recorded


def test_divergent_recovery_never_overwrites_existing_history_and_reports_fork(tmp_path):
    from _promise_sync import pair,sync
    i,a,b=pair(tmp_path)
    original=i.add(a,'Common history')
    sync(i,a); sync(i,b)
    i.add(a,'Left independent tail')
    i.add(b,'Right independent tail')
    i.add(b,'Unrelated writer',writer='other@fixture')
    before={p.name:p.read_bytes() for p in (b/'ledger').glob('*.jsonl')}
    sync(i,a)
    result=i.ledger(b,'cycle',check=False)
    after={p.name:p.read_bytes() for p in (b/'ledger').glob('*.jsonl')}
    assert all(after.get(name)==data for name,data in before.items()), 'recovery changed a refused fork or unrelated history'
    assert original in i.state(b)[0]
    diagnostic=(result.stdout+result.stderr+str(i.state(b)[1])).lower()
    assert any(word in diagnostic for word in ('fork','diverg','conflict','refus')), diagnostic


def test_recovery_extends_a_short_valid_prefix_without_losing_original_bytes(tmp_path):
    from _promise_sync import pair,sync
    i,a,b=pair(tmp_path)
    first=i.add(a,'First record'); sync(i,a); sync(i,b)
    path=next((b/'ledger').glob('*.jsonl')); short=path.read_bytes()
    saved=i.git(b,'rev-parse','HEAD').stdout.strip()
    second=i.add(a,'Second record'); sync(i,a)
    assert path.read_bytes()==short
    i.ledger(b,'cycle',check=False)
    full=(a/'ledger'/path.name).read_bytes()
    assert path.read_bytes()==full and full.startswith(short)
    assert {first,second}<=set(i.state(b)[0])
    assert i.git(b,'show',saved+':ledger/'+path.name).stdout.encode()==short
