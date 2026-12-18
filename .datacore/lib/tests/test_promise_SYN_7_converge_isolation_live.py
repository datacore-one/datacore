"""Real local Git transport and current sync caller; no network or internal mocks."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair


def test_broken_repository_does_not_stop_registered_healthy_repository(tmp_path):
    i, a, b = pair(tmp_path)
    (a / ".datacore" / "sync-phase").write_text("gitsync\n")
    (b / ".datacore" / "sync-phase").write_text("gitsync\n")
    i.git(a, "checkout", "-qb", "unfinished")
    (b / "healthy.md").write_text("still flows")
    # Real dispatcher, with alert transport captured by an inert local command.
    i.env["DATACORE_ALERT_COMMAND"] = "true"
    r = i.py(
        "import sys; from pathlib import Path; import gitsync; "
        "raise SystemExit(gitsync.run(Path(sys.argv[1]),also=[Path(sys.argv[2]),Path(sys.argv[3])]))",
        i.root,
        a,
        b,
        check=False,
    )
    assert r.returncode != 0, "broken repo was not reported"
    remote = i.git(b, "show", "origin/main:healthy.md", check=False)
    assert remote.returncode == 0 and remote.stdout == "still flows"
