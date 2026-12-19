"""A failed real reviewer process never becomes a completed independent review.

Exercise the current cross-model review CLI and its readiness reader. Only the
external GitHub/model executables are inert local fixtures; no model, credential,
network request or real PR comment is used. This is a reviewer, not a task doer.
"""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB


def review_install(tmp_path, mode):
    i = Install(tmp_path)
    i.repo()
    (i.root / 'install.yaml').write_text('roles:\n  system: team\nspaces:\n  team:\n    path: 1-team\n')
    registry = i.root / '.datacore/registry'
    registry.mkdir()
    (registry / 'principals.yaml').write_text(
        'principals:\n  reviewer: {kind: agent}\n'
        'cross_model_audit:\n  agents: {reviewer: claude}\n  nightly_cap_usd: {reviewer: 10}\n'
        '  models:\n    claude: {transport: claude-cli, model: fixture-reviewer}\n')
    binaries = i.home / 'bin'
    binaries.mkdir()
    github = binaries / 'gh'
    github.write_text(f'#!{sys.executable}\n' + r'''import json,sys
from pathlib import Path
comments=Path.home()/'fixture-comments.json'
args=sys.argv[1:]
if args[:2]==['pr','view']:
    fields=args[args.index('--json')+1]
    if fields=='comments': print(json.dumps({'comments':json.loads(comments.read_text()) if comments.exists() else []}))
    else: print(json.dumps({'title':'Review fixture','body':'Inspect the local fixture diff'}))
elif args[:2]==['pr','diff']: print('diff --git a/example.txt b/example.txt\n+fixture')
elif args[:2]==['pr','comment']:
    assert args[-2:]==['--body-file','-'], args
    rows=json.loads(comments.read_text()) if comments.exists() else []
    rows.append({'body':sys.stdin.read()}); comments.write_text(json.dumps(rows))
else: raise SystemExit('unexpected local GitHub command: '+repr(args))
''')
    reviewer = binaries / 'claude'
    reviewer.write_text(f'#!{sys.executable}\nMODE={mode!r}\n' + '''import json,subprocess,sys
from pathlib import Path
Path.home().joinpath('reviewer-entered').write_text('reviewer ran')
if MODE=='crash': raise SystemExit(7)
if MODE=='non-json': print('reviewer output unavailable'); raise SystemExit(0)
if MODE=='sleep':
    import time
    time.sleep(2)
if MODE=='provider-timeout':
    try: subprocess.run([sys.executable,'-c','import time; time.sleep(1)'],timeout=.02,check=True)
    except subprocess.TimeoutExpired:
        print(json.dumps({'is_error':True,'result':'Reviewer timed out; no verdict','total_cost_usd':0})); raise SystemExit(0)
print(json.dumps({'is_error':False,'result':'Looks right: fixture reviewed','total_cost_usd':0,
                  'modelUsage':{'fixture-reviewer':{}}}),flush=True)
if MODE=='crash-after-answer': raise SystemExit(7)
''')
    for binary in (github, reviewer):
        binary.chmod(0o755)
    i.env['PATH'] = str(binaries) + ':' + i.env['PATH']
    return i


@pytest.mark.parametrize('mode', ['success', 'crash', 'non-json', 'provider-timeout', 'crash-after-answer'])
def test_review_failure_never_counts_as_completed_review(tmp_path, mode):
    i = review_install(tmp_path, mode)
    url = 'https://github.com/fixture/review-only/pull/1'
    query = ('import json,sys; import cross_model_audit as A; '
             'print(json.dumps({"reviews":A.pr_reviews(sys.argv[1]),"ready":A.pr_ready(sys.argv[1],"glm")}))')
    assert json.loads(i.py(query, url).stdout) == {'reviews': [], 'ready': False}
    result = i.process([sys.executable, LIB / 'cross_model_audit.py', 'review', '--pr', url,
                        '--author-family', 'glm', '--post'], check=False)
    assert (i.home / 'reviewer-entered').exists(), result.stdout + result.stderr
    comments_file = i.home / 'fixture-comments.json'
    comments = json.loads(comments_file.read_text()) if comments_file.exists() else []
    counted = json.loads(i.py(query, url).stdout)
    if mode == 'success':
        assert result.returncode == 0 and len(comments) == 1 and counted['ready'] is True
        assert counted['reviews'] == [{'family': 'claude', 'kind': 'comment'}]
        assert 'Looks right: fixture reviewed' in comments[0]['body']
    else:
        # Reporting a failure in a plain comment is allowed; counting it as a review is not.
        assert counted == {'reviews': [], 'ready': False}, (
            'failed reviewer counted as an independent review', mode, result.returncode, comments, counted)


def test_public_reviewer_transport_times_out_a_real_process_without_a_review(tmp_path):
    # This is the actual OS timeout path; the CLI case above covers the provider's error envelope.
    i = review_install(tmp_path, 'sleep')
    result = i.py('''import json,subprocess
import cross_model_audit as A
try:
    A.call_model('claude','Inspect the fixture',max_usd=1,timeout_s=.5)
except subprocess.TimeoutExpired:
    print(json.dumps({'timed_out':True,'ready':A.pr_ready('https://github.com/fixture/review-only/pull/1','glm')}))
else:
    raise AssertionError('sleeping reviewer returned a result after the timeout')
''')
    assert (i.home / 'reviewer-entered').exists()
    assert json.loads(result.stdout) == {'timed_out': True, 'ready': False}
    assert not (i.home / 'fixture-comments.json').exists()
