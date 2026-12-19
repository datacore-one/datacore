"""Actual taskrun CLI/adapter; only the external model executable is inert."""
import json
import sys

from _promise_live import Install, LIB


class RunnerBoundary:
    def __init__(self, path, cap=100):
        self.install = i = Install(path)
        self.space = i.repo()
        (self.space / '0-inbox').mkdir()
        self.mode = i.home / 'runtime-answer.json'
        self.calls_file = i.home / 'external-calls.jsonl'
        self.answer()
        program = f'''import json,re,sys,time
from pathlib import Path
prompt=sys.stdin.read()
tid=re.search(r"^Task id: (.+)$",prompt,re.M).group(1)
mode=json.loads(Path({str(self.mode)!r}).read_text())
with Path({str(self.calls_file)!r}).open('a') as out: out.write(json.dumps({{'task':tid,'at':time.monotonic()}})+'\\n')
target=Path({str(self.space)!r})/'0-inbox'/f'{{tid}}.txt'
if mode['outcome']=='success':
    target.parent.mkdir(exist_ok=True)
    target.write_text('Saved result for '+tid)
print(json.dumps({{'is_error':mode['outcome']!='success',
 'subtype':'success' if mode['outcome']=='success' else 'error',
 'total_cost_usd':mode['cost'],
 'result':str(target) if mode['outcome']=='success' else 'usage limit resets later'}}))
'''
        # Bootstrap the existing CLI fixture before any work exists. It writes
        # the inert executable and sanctioned environment, but calls no model.
        empty = i.run_cli(self.space, '', runtime_program=program)
        assert empty.returncode == 0 and not self.calls_file.exists(), empty.stdout + empty.stderr
        self.registry = i.root / '.datacore/registry/principals.yaml'
        self.registry.write_text(json.dumps({'principals': {'miles': {
            'kind': 'agent', 'writes_as': ['miles', 'nightshift'],
            'budget_monthly_usd': cap}}}))
        declared = json.loads(i.process([sys.executable, LIB / 'principals_check.py',
                                         '--root', i.root, '--json']).stdout)
        assert declared[0]['budget'] == cap
        assert 'budget: not declared' not in declared[0]['missing']

    def answer(self, outcome='success', cost=0.25):
        self.mode.write_text(json.dumps({'outcome': outcome, 'cost': cost}))

    def add(self, title, priority='B'):
        tid = self.install.add(self.space, title, priority=priority, properties={
            'DONE_WHEN': 'A nonempty task-specific artifact is saved',
            'SURFACE': f'{self.space.name}/0-inbox/'})
        self.install.ledger(self.space, 'set', tid, f'check=test -s 0-inbox/{tid}.txt')
        return tid

    def run(self):
        result = self.install.process([
            sys.executable, '-m', 'taskrun', 'run', '--space', self.space,
            '--writer', 'miles@fixture', '--executor', 'claude-code',
            '--people', 'owner', '--offline'], check=False)
        assert result.returncode in (0, 3), result.stdout + result.stderr
        return json.loads(result.stdout)

    def calls(self):
        return [row['task'] for row in self.call_records()]

    def call_records(self):
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()] if self.calls_file.exists() else []

    def expire_quiet_interval(self):
        # Existing public clock seam, not a fictional runtime setting. A fresh
        # runner then reads the real durable block written by this producer.
        self.install.py("from datetime import datetime,timezone,timedelta; import claim_backoff as B; "
                        "B.record_failure('miles','usage limit',now=datetime.now(timezone.utc)-B.PROBE_AFTER-timedelta(seconds=1))")

    def blocked(self):
        return json.loads(self.install.py("import json,claim_backoff as B; print(json.dumps(B.status('miles')[0]))").stdout)
