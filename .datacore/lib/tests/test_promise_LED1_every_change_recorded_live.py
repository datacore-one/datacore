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
    i.ledger(s, "set", tid, "title=Updated report")
    r = i.run([s])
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


def test_org_adapter_edit_is_recorded_before_regenerating_the_list(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    i.py("import sys; from pathlib import Path; from ledger_project_org import project_space; project_space(Path(sys.argv[1]))", s)
    result = i.process([sys.executable, LIB / "org_workspace_adapter.py", "update",
                        "--file", s / "org/next_actions.org", "--id", tid,
                        "--heading", "Edited through Org adapter"])
    assert not json.loads(result.stdout).get('error'), result.stdout
    assert i.state(s)[0][tid]['title'] == 'Edited through Org adapter'
    records = [json.loads(line) for path in (s / 'ledger').glob('*.jsonl') for line in path.read_text().splitlines()]
    edits = [e for e in records if e['task'] == tid and e['data'].get('title') == 'Edited through Org adapter']
    assert len(edits) == 1 and edits[0]['writer'] == 'owner@fixture', edits
    assert 'Edited through Org adapter' in (s / 'org/next_actions.org').read_text()
