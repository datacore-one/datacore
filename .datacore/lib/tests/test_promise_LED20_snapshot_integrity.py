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
    assert p.returncode != 0 or "problem" in p.stdout.lower() or p.stderr.strip(), (
        "public state CLI hid read errors"
    )
