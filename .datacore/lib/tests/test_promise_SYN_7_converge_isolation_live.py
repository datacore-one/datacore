"""Real local Git transport and current sync caller; no network or internal mocks."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_sync import pair
from _promise_live import LIB
import pytest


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
    attention = (i.home / 'state/sync-attention.txt').read_text()
    assert a.name in attention and 'unfinished' in attention and 'branch' in attention.lower(), attention
    status = (i.home / 'state/sync-status.txt').read_text()
    assert status.startswith('FAIL') and a.name in status, status
    remote = i.git(b, "show", "origin/main:healthy.md", check=False)
    assert remote.returncode == 0 and remote.stdout == "still flows"


@pytest.mark.parametrize('obstructed', [False, True])
def test_current_projection_batch_isolates_a_failed_space_and_names_it(tmp_path, obstructed):
    i, a, b = pair(tmp_path)
    for space in (a, b):
        (space / '.datacore/events').mkdir()
        i.add(space, f'Report in {space.name}')
    if obstructed:
        (a / 'org/next_actions.org').mkdir()  # a real filesystem obstruction
    result = i.process([sys.executable, LIB / 'ledger_project_org.py', '--root', i.root, '--all'], check=False)
    if obstructed:
        assert result.returncode != 0, 'failed projection was silently accepted'
        assert a.name in result.stdout + result.stderr, 'failed space was not named'
    else:
        assert result.returncode == 0 and (a / 'org/next_actions.org').is_file(), result.stderr
    assert (b / 'org/next_actions.org').is_file(), 'one failed projection prevented healthy-space printing'
