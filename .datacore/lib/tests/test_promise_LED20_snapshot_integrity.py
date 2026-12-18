"""Approved architecture guarantee: real caller and observable behavior."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pytest
from _promise_live import Install
from _promise_arch import observe


@pytest.mark.parametrize("mutate", ["state", "snapshot"])
def test_caller_mutation_never_poisoned_a_later_read(tmp_path, mutate):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    r = observe(
        i,
        """from pathlib import Path
+import taskledger as L
+s=Path(sys.argv[1]); tid=sys.argv[2]
+state,problems,snapshot=L.state_with_snapshot(s)
+assert not problems
+if sys.argv[3]=='state': state[tid]['title']='invented'
+else: snapshot.state[tid]['title']='invented'
+again,problems,snapshot=L.state_with_snapshot(s,snapshot)
+result={'title':again[tid]['title'],'problems':problems}
+""".replace("\n+", "\n"),
        s,
        tid,
        mutate,
    )
    assert r["result"] == {"title": "Write the report", "problems": []}, r


def test_cache_refreshes_and_corruption_is_never_hidden(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    r = observe(
        i,
        """from pathlib import Path
+import taskledger as L
+s=Path(sys.argv[1]); tid=sys.argv[2]
+_,_,snapshot=L.state_with_snapshot(s)
+L.Ledger(s,'owner@fixture').set(tid,title='Changed')
+state,problems,snapshot=L.state_with_snapshot(s,snapshot)
+assert state[tid]['title']=='Changed' and not problems
+with next((s/'ledger').glob('*.jsonl')).open('a') as h: h.write('{bad\\n')
+state,problems,snapshot=L.state_with_snapshot(s,snapshot)
+result={'problems':problems}
+""".replace("\n+", "\n"),
        s,
        tid,
    )
    assert r["result"]["problems"], r
    p = i.ledger(s, "state", check=False)
    output = p.stdout + p.stderr
    assert any(problem in output for problem in r["result"]["problems"]), (
        "public state CLI hid the specific ledger read error",
        r["result"],
        output,
    )


def test_public_reader_reaches_snapshot_and_returns_healthy_state(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    tid = i.add(s)
    r = observe(
        i,
        "from pathlib import Path; import taskledger as L; "
        "state,problems=L.state_of(Path(sys.argv[1])); "
        "result={'state':state,'problems':problems}",
        s,
    )
    assert r["result"]["state"][tid]["title"] == "Write the report"
    assert not r["result"]["problems"]
    assert ["taskledger.py", "state_with_snapshot"] in r["calls"], (
        "public state reader does not use the snapshot helper",
        r,
    )
