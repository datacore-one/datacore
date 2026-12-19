"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair, sync


def test_refused_large_file_is_named_while_safe_files_and_history_flow(tmp_path):
    i, a, b = pair(tmp_path)
    tid = i.add(a)
    with (a / "oversized.txt").open("wb") as stream:
        stream.truncate(51 * 1024 * 1024)
    (a / "safe.md").write_text("safe")
    result = sync(i, a)
    sync(i, b)
    assert "oversized.txt" in json.dumps(result), result
    assert (b / "safe.md").read_text() == "safe"
    assert tid in i.state(b)[0]
    assert not (b / "oversized.txt").exists()
    # Route the actual sync result through the production report and alert path.
    alert = i.home / "owner-alert.txt"
    program = i.home / "alert.py"
    program.write_text("import sys\nfrom pathlib import Path\n"
                       f"Path({str(alert)!r}).write_text(sys.stdin.read())\n")
    import shlex
    i.env["DATACORE_ALERT_COMMAND"] = f"{shlex.quote(sys.executable)} {shlex.quote(str(program))}"
    i.py("import sys,json; from pathlib import Path; import gitsync; "
         "gitsync.report([json.loads(sys.argv[1])],state_dir=Path(sys.argv[2]))", json.dumps(result), i.home / "sync-state")
    attention = (i.home / "sync-state/sync-attention.txt").read_text()
    assert "oversized.txt" in attention
    assert alert.exists() and "oversized.txt" in alert.read_text(), "owner was not alerted to the refused file"
