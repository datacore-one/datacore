"""Real local Git transport and current sync caller; no network or internal mocks."""

import json
import sys
from pathlib import Path
import pytest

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
    # The retained contract requires the owner-facing report to name the file;
    # only commit-hook refusals (not every size note) promise an alert route.


@pytest.mark.parametrize('route', ['space-sync', 'dispatcher'])
def test_real_commit_hook_refusal_keeps_local_file_and_syncs_both_directions(tmp_path, route):
    from _promise_sync import commit
    import shlex

    i, a, b = pair(tmp_path)
    commit(i, b, 'incoming.md', 'Remote authored content')
    i.git(b, 'push')
    hooks = i.home / 'hooks'
    hooks.mkdir()
    hook = hooks / 'pre-commit'
    hook.write_text(f'#!{sys.executable}\nimport subprocess,sys\n'
                    "paths=subprocess.check_output(['git','diff','--cached','--name-only'],text=True).splitlines()\n"
                    "if 'org/inbox.org' in paths:\n"
                    "    print('INVALID ORG TAGS: org/inbox.org line 3 (:bad tag:)',file=sys.stderr)\n"
                    "    raise SystemExit(1)\n")
    hook.chmod(0o755)
    i.git(a, 'config', 'core.hooksPath', str(hooks))
    inbox = '* TODO capture\n* TODO another\n* TODO tagged :bad tag:\n'
    (a / 'org/inbox.org').write_text(inbox)
    (a / 'safe.md').write_text('Locally authored content')
    tid = i.add(a)
    sink = i.home / 'alert.py'
    sink.write_text('import sys\nfrom pathlib import Path\nPath.home().joinpath("alerts.txt").write_text(sys.stdin.read())\n')
    i.env['DATACORE_ALERT_COMMAND'] = f'{shlex.quote(sys.executable)} {shlex.quote(str(sink))}'
    if route == 'space-sync':
        report = json.dumps(sync(i, a))
    else:
        registry = i.root / '.datacore/registry'
        registry.mkdir()
        (registry / 'repositories.yaml').write_text('repositories:\n  1-source:\n    category: knowledge\n')
        result = i.py("from pathlib import Path; import sys,gitsync; "
                      "gitsync.run(Path(sys.argv[1]),names=['1-source'],state_dir=Path(sys.argv[2]))", i.root, i.home / 'sync-state')
        report = result.stdout + (i.home / 'sync-state/sync-attention.txt').read_text()
    sync(i, b)
    assert 'org/inbox.org' in report, report
    assert (b / 'safe.md').read_text() == 'Locally authored content'
    assert tid in i.state(b)[0]
    assert (a / 'incoming.md').read_text() == 'Remote authored content'
    assert (a / 'org/inbox.org').read_text() == inbox, 'refused working content was lost'
