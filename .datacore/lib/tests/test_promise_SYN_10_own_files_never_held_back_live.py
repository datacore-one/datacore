"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync
import pytest


@pytest.mark.parametrize("size", [1024, 51 * 1024 * 1024])
def test_generated_ledger_record_is_either_shared_or_writer_reports_refusal(tmp_path, size):
    i, a, b = pair(tmp_path)
    # A legitimate app write large enough to hit the sync file-size guard.
    p = i.py(
        "from pathlib import Path\nimport sys\nimport taskledger as L\n"
        "try:\n    print(L.Ledger(Path(sys.argv[1]),'owner@fixture').add('Generated record',body='x'*int(sys.argv[2])))\n"
        "except (ValueError, PermissionError) as exc:\n    print(str(exc),file=sys.stderr)\n    raise SystemExit(3)\n",
        a,
        size,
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
        assert p.returncode == 3, ('writer crashed instead of deliberately refusing',p.stderr)
        assert size > 1024, "ordinary generated record was refused"
        explanation = (p.stdout + p.stderr).lower()
        assert any(word in explanation for word in ("size", "large", "limit", "bytes")), (
            "writer did not explain a deliberate size refusal", explanation
        )
