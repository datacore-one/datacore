"""Restored promise evaluated through the current ledger and real disk/process boundaries."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB, ROOT
import re
import subprocess


def test_tasks_notes_and_history_remain_in_own_repository(tmp_path):
    i = Install(tmp_path)
    a = i.repo("1-one")
    b = i.repo("2-two")
    tid = i.add(a, "Same heading")
    other = i.add(b, "Same heading")
    (a / "note.md").write_text("Private to one\n")
    i.run([a, b])
    assert tid in i.state(a)[0] and tid not in i.state(b)[0]
    assert other in i.state(b)[0] and other not in i.state(a)[0]
    assert not (b / "note.md").exists()
    for space, foreign in [(a, other), (b, tid)]:
        assert all(foreign not in json.dumps(e) for e in i.records(space))
    # A caller starting in another space still writes to the explicit task home.
    i.process([sys.executable, LIB / 'taskledger.py', '--space', b, '--writer', 'agent@fixture',
               'set', other, 'title=Agent edit from elsewhere'], cwd=a)
    assert i.state(b)[0][other]['title'] == 'Agent edit from elsewhere'
    assert all(other not in p.read_text() for p in (a / 'ledger').glob('*.jsonl'))


def test_public_org_boundary_rejects_cross_space_and_loose_sources(tmp_path):
    i = Install(tmp_path)
    a, b = i.repo('1-one'), i.repo('2-two')
    alias = a / 'org/borrowed.org'
    alias.symlink_to(b / 'org/inbox.org')
    loose = i.root / 'loose.org'
    loose.write_text('* TODO Loose\n')
    result = json.loads(i.py("import sys,json; from org_space import ledger_space_for_file as home; "
                            "print(json.dumps([str(home(p)) if home(p) else None for p in sys.argv[1:]]))",
                            a / 'org/inbox.org', b / 'org/inbox.org', alias, loose).stdout)
    assert result == [str(a), str(b), None, None], result
    c = i.repo('3-alias')
    (c / 'org/inbox.org').unlink()
    (c / 'org').rmdir()
    (c / 'org').symlink_to(b / 'org', target_is_directory=True)
    boundary = i.py("import sys; from org_space import ledger_space_for_file,validate_org_write_path; "
                    "assert ledger_space_for_file(sys.argv[1]) is None; validate_org_write_path(sys.argv[1])",
                    c / 'org/inbox.org', check=False)
    assert boundary.returncode != 0 and 'space boundary' in boundary.stderr, boundary.stderr


def test_same_heading_org_admissions_remain_in_their_explicit_space(tmp_path):
    i = Install(tmp_path)
    spaces = [i.repo('1-one'), i.repo('2-two')]
    ids = []
    for space in spaces:
        i.py('from pathlib import Path; import sys; from ledger_project_org import project_space; project_space(Path(sys.argv[1]))', space)
        result = i.process([sys.executable, LIB / 'org_workspace_adapter.py', 'add', '--file', space / 'org/next_actions.org',
                            '--allow-any-file', '--heading', 'Same admitted heading', '--state', 'NEXT'])
        ids.append(json.loads(result.stdout)['id'])
    assert ids[0] != ids[1]
    for space, own, foreign in zip(spaces, ids, reversed(ids)):
        assert own in i.state(space)[0] and foreign not in i.state(space)[0]
        assert i.state(space)[0][own]['title'] == 'Same admitted heading'


def test_installed_repositories_do_not_track_another_spaces_content():
    spaces = sorted(p for p in ROOT.glob('[0-9]*-*') if (p / '.git').exists())
    assert spaces, 'space repositories unavailable: boundary not verified'
    def tracked(path, *patterns):
        result = subprocess.run(['git', '-C', str(path), 'ls-files', '--', *patterns],
                                text=True, capture_output=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return result.stdout.splitlines()
    assert not tracked(ROOT, '[0-9]*-*'), 'core tracks space content'
    names = '|'.join(re.escape(p.name) for p in spaces)
    matcher = re.compile(r'(^|/)(' + names + r')/')
    for space in spaces:
        foreign = [p for p in tracked(space) if (m := matcher.search(p)) and m.group(2) != space.name]
        assert not foreign, (space.name, foreign[:3])
