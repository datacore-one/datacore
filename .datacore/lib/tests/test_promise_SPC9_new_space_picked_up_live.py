"""Restored promise through real current callers and isolated persisted state."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB


def test_one_space_marker_reaches_sync_ledger_and_context(tmp_path):
    i = Install(tmp_path)
    s = i.repo("12-new-team")
    i.add(s)
    (s / "CLAUDE.base.md").write_text("# New team\nUnique context.\n")
    i.git(s, "add", "CLAUDE.base.md")
    i.git(s, "commit", "-qm", "fixture context", "--", "CLAUDE.base.md")
    r = i.py(
        "import json,sys; from pathlib import Path; import gitsync,ledger_health,context_merge; "
        "root=Path(sys.argv[1]); print(json.dumps({'sync':[(str(p),c) for p,c in gitsync.repositories(root)],"
        "'health':ledger_health.check(root),'context':[(str(p),n) for p,n in context_merge.find_all_contexts(root)]}))",
        i.root,
    )
    result = json.loads(r.stdout)
    assert [str(s), "knowledge"] in result["sync"]
    assert result["health"]["spaces_verified"] == 1 and result["health"]["ok"] is True
    assert [str(s), "CLAUDE"] in result["context"]
    i.process([sys.executable, LIB / "context_merge.py", "rebuild", "--all", "--path", i.root])
    assert "Unique context." in (s / "CLAUDE.md").read_text()
    remote = tmp_path / "new-space.git"
    i.process(["git", "init", "--bare", "-q", "-b", "main", remote])
    i.git(s, "remote", "add", "origin", str(remote))
    synced = i.py("from pathlib import Path; import sys,gitsync; "
                  "raise SystemExit(gitsync.run(Path(sys.argv[1])))", i.root, check=False)
    assert synced.returncode == 0, (synced.stdout, synced.stderr)
    clone = tmp_path / "received-new-space"
    i.process(["git", "clone", "-q", remote, clone])
    assert "Unique context." in (clone / "CLAUDE.base.md").read_text()
    assert i.state(clone)[0], "discovery did not result in transmitted task history"
