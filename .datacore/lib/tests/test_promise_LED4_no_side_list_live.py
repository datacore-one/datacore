"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install
from _promise_history import archived_judge, migration
import json
import pytest


def test_corrupt_record_is_flagged_even_with_an_exception_list(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    i.add(s)
    p = next((s / "ledger").glob("*.jsonl"))
    with p.open("a") as h:
        h.write("{broken\n")
    registry=i.root/'.datacore/registry'; registry.mkdir()
    (registry/'ledger-exceptions.yaml').write_text('version: 1\nmalformed_hash:\n  - {space: 1-team, log: owner@fixture.jsonl, seq: 2, recorded: invalid, computed: invalid}\ninvalid_signature:\n  - {space: 1-team, log: owner@fixture.jsonl, seq: 2, hash: invalid, sig_sha256: invalid, disposition: void, reason: side list}\n')
    check = i.ledger(s, "check", check=False)
    assert check.returncode != 0 and "not JSON" in check.stdout


def test_new_cancel_is_refused_before_it_can_be_saved(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    before = {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")}
    p = i.py(
        "import sys; from pathlib import Path; import taskledger as L; "
        "L.Ledger(Path(sys.argv[1]),'owner@fixture').append('void',sys.argv[2],{'reason':'cancel old record'})",
        s,
        tid,
        check=False,
    )
    assert p.returncode != 0, (
        "new cancelling event was accepted instead of a forward correction"
    )
    assert {p.name: p.read_bytes() for p in (s / "ledger").glob("*.jsonl")} == before
    assert "set" in (p.stdout + p.stderr).lower(), "refusal does not name the forward edit"


@pytest.mark.parametrize('bad',['chain','writer'])
def test_structurally_valid_bad_record_is_not_excused_by_real_side_list_schema(tmp_path,bad):
    i=Install(tmp_path); s=i.repo(); tid=i.add(s)
    i.ledger(s,'set',tid,'title=Later')
    path=next((s/'ledger').glob('*.jsonl')); lines=path.read_text().splitlines(); entry=json.loads(lines[-1])
    entry['prev' if bad=='chain' else 'writer']='invalid' if bad=='chain' else 'other@fixture'
    lines[-1]=json.dumps(entry,sort_keys=True,separators=(',',':')); path.write_text('\n'.join(lines)+'\n')
    registry=i.root/'.datacore/registry'; registry.mkdir()
    (registry/'ledger-exceptions.yaml').write_text('version: 1\nmalformed_hash:\n  - {space: 1-team, log: owner@fixture.jsonl, seq: 2, recorded: invalid, computed: invalid}\ninvalid_signature: []\n')
    result=i.ledger(s,'check',check=False)
    assert result.returncode!=0 and ('chain broken' if bad=='chain' else 'written by') in result.stdout


def test_original_verifier_and_key_evidence_remain_available_from_git(tmp_path):
    archived_judge(tmp_path, "LED4")


def test_actual_migration_preserves_historically_voided_record_effect(tmp_path):
    migration(tmp_path, "side-list")
