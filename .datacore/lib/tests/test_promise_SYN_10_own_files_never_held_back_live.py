"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync


def test_generated_ledger_record_is_either_shared_or_writer_reports_refusal(tmp_path):
    i, a, b = pair(tmp_path)
    # A legitimate app write large enough to hit the sync file-size guard.
    p = i.py(
        "from pathlib import Path; import sys; import taskledger as L; "
        "print(L.Ledger(Path(sys.argv[1]),'owner@fixture').add('Generated record',body='x'*(51*1024*1024)))",
        a,
        check=False,
    )
    result = sync(i, a)
    sync(i, b)
    if p.returncode == 0:
        assert p.stdout.strip() in i.state(b)[0], (
            "writer reported success but its own generated ledger file was withheld: "
            + json.dumps(result)
        )
    else:
        assert p.stderr.strip(), "writer refused without explaining why"
