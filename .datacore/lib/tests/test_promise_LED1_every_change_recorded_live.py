"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB


def test_changes_and_agent_execution_are_ordered_in_the_owning_space(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    other = i.repo('2-other')
    other_tid = i.add(other, 'Other-space report')
    i.ledger(s, "set", tid, "title=Updated report")
    r = i.run([s, other])
    rows = [
        json.loads(line)
        for p in (s / "ledger").glob("*.jsonl")
        for line in p.read_text().splitlines()
    ]
    history = sorted(rows, key=lambda e: (e["lc"], e["writer"], e["n"]))
    changes = [e for e in history if e["task"] == tid]
    assert (
        changes[0]["type"] == "create"
        and changes[0]["data"]["title"] == "Write the report"
    )
    assert any(e["data"].get("title") == "Updated report" for e in changes)
    # Compare observed operations, not a sorted list against itself.
    create = next(e for e in changes if e["type"] == "create")
    rename = next(e for e in changes if e["data"].get("title") == "Updated report")
    claim = next(e for e in changes if e["type"] == "claim")
    review = next(e for e in changes if e["data"].get("state") == "REVIEW")
    assert create["lc"] < rename["lc"] < claim["lc"] < review["lc"]
    assert claim["writer"] == "miles@fixture" and review["writer"] == "miles@fixture"
    assert r["calls"] and any(e["data"].get("state") == "REVIEW" for e in changes)
    assert i.records(s)[-1]["data"]["tasks"][0]["task"] == tid
    assert sorted(c['id'] for c in r['calls']) == sorted([tid, other_tid])
    for space, own, foreign in ((s, tid, other_tid), (other, other_tid, tid)):
        runs = [record for record in i.records(space) if record['type'] == 'run']
        assert len(runs) == 1 and [t['task'] for t in runs[0]['data']['tasks']] == [own], runs
        assert all(foreign not in path.read_text() for path in (space / 'ledger').glob('*.jsonl'))


def test_org_adapter_edit_is_recorded_before_regenerating_the_list(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    i.py("import sys; from pathlib import Path; from ledger_project_org import project_space; project_space(Path(sys.argv[1]))", s)
    result = i.process([sys.executable, LIB / "org_workspace_adapter.py", "update",
                        "--file", s / "org/next_actions.org", "--id", tid,
                        "--heading", "Edited through Org adapter", '--state', 'WAITING', '--scheduled', '2099-01-01'])
    assert not json.loads(result.stdout).get('error'), result.stdout
    assert i.state(s)[0][tid]['title'] == 'Edited through Org adapter'
    records = [json.loads(line) for path in (s / 'ledger').glob('*.jsonl') for line in path.read_text().splitlines()]
    edits = [e for e in records if e['task'] == tid and e['data'].get('title') == 'Edited through Org adapter']
    assert len(edits) == 1 and edits[0]['writer'] == 'owner@fixture', edits
    for field, value in (('state', 'WAITING'), ('scheduled', '2099-01-01')):
        events = [e for e in records if e['task'] == tid and e['data'].get(field) == value]
        assert len(events) == 1 and events[0]['lc'] > records[0]['lc'], events
        assert i.state(s)[0][tid][field] == value
    assert 'Edited through Org adapter' in (s / 'org/next_actions.org').read_text()
