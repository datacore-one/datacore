"""Concurrent callers cannot cross-contaminate executor scope or accounting."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import pytest

from types import SimpleNamespace

import taskledger
from executors.base import Executor


def read_events(space):
    """The space's task-ledger log entries as type, actor, payload."""
    return [SimpleNamespace(type=e['type'], actor=taskledger.actor(e['writer']), payload=e['data'])
            for e in taskledger.log_entries(space)]


@pytest.fixture
def declared_executor(tmp_path, monkeypatch):
    import actor_identity
    registry = tmp_path / 'principals.yaml'
    registry.write_text('principals:\n  fixture-executor: {writes_as: [worker]}\n')
    monkeypatch.setattr(actor_identity, 'PRINCIPALS', registry)


class DelayedExecutor(Executor):
    name = 'delayed-test'

    def _invoke(self, prompt, timeout_s):
        self._model = prompt
        self._cost_estimated = prompt == 'first'
        self._in_band_error = 'first error' if prompt == 'first' else None
        time.sleep(0.05)
        return str(self._cwd), 1


def test_shared_executor_retains_each_runs_scope_and_accounting(tmp_path, monkeypatch):
    monkeypatch.delenv('DATACORE_NO_SPEND', raising=False)
    monkeypatch.setenv('DATACORE_ACTOR', 'ambient-actor')
    for name in ('first', 'second'):
        (tmp_path / name / '.datacore').mkdir(parents=True)
        (tmp_path / name / '.datacore' / 'ledger-phase').write_text('taskledger\n')
    ex = DelayedExecutor()
    start = threading.Barrier(2)

    def run(name):
        start.wait()
        return ex.run(name, cwd=tmp_path / name, space=tmp_path / name, item=name, actor=name)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(run, ['first', 'second']))
    assert first.text == str(tmp_path / 'first')
    assert second.text == str(tmp_path / 'second')
    assert (first.model, second.model) == ('first', 'second')
    assert (first.error, second.error) == ('first error', None)
    for name in ('first', 'second'):
        events = read_events(tmp_path / name)
        assert len(events) == 1
        assert events[0].actor == name
        assert events[0].payload['item'] == name
        assert events[0].payload['model'] == name
        assert (':est' in events[0].payload['ref']) == (name == 'first')


def test_claude_binds_guard_and_keeps_prompt_out_of_process_arguments(tmp_path, monkeypatch, declared_executor):
    import json
    import subprocess
    import executors.claude_code as module
    monkeypatch.setenv('DATACORE_NO_SPEND', '1')
    monkeypatch.setenv('DATACORE_ACTOR', 'worker')
    monkeypatch.setenv('DATACORE_POLICY_GRANTED', 'payment')
    monkeypatch.setenv('DATACORE_POLICY_PRINCIPAL', 'forged')
    monkeypatch.setattr(module.shutil, 'which', lambda name: '/fake/claude')
    captured = {}
    def run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return subprocess.CompletedProcess(command, 0, json.dumps({'result': 'ok'}), '')
    monkeypatch.setattr(module, 'run_process', run)
    result = module.ClaudeCodeExecutor().run('private task content', cwd=tmp_path, actor='worker')
    assert result.error is None
    assert 'private task content' not in captured['command']
    assert captured['input'] == 'private task content'
    settings = json.loads(captured['command'][captured['command'].index('--settings') + 1])
    assert settings['hooks']['PreToolUse'][0]['matcher'] == '*'
    assert captured['env']['DATACORE_POLICY_GRANTED'] == ''
    assert captured['env']['DATACORE_POLICY_PRINCIPAL'] == 'fixture-executor'


def test_openclaw_uses_isolated_workspace_and_preserves_unicode_output(tmp_path, monkeypatch, declared_executor):
    import json
    import subprocess
    import executors.openclaw as module
    monkeypatch.setenv('DATACORE_NO_SPEND', '1')
    monkeypatch.setenv('DATACORE_ACTOR', 'worker')
    monkeypatch.setattr(module.shutil, 'which', lambda name: '/fake/openclaw')
    captured = {}
    body = 'result with │ diagram\n◇ data'
    def run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return subprocess.CompletedProcess(command, 0, json.dumps({'ok': True, 'status': 'ok', 'final': body, 'costUsd': 0.02, 'model': 'observed'}), '')
    monkeypatch.setattr(module, 'run_process', run)
    result = module.OpenClawExecutor().run('private content', cwd=tmp_path)
    assert result.error is None and result.text == body
    assert result.model == 'observed' and result.cost_cents == 2
    assert captured['command'][1:3] == ['agent', 'exec']
    assert captured['command'][captured['command'].index('--cwd') + 1] == str(tmp_path)
    assert '--state-dir' not in captured['command'] and '--agent' not in captured['command']
    assert captured['input'] == 'private content'
    assert captured['env']['DATACORE_POLICY_PRINCIPAL'] == 'fixture-executor'


@pytest.mark.parametrize('backend', ['claude_code', 'openclaw'])
def test_executor_refuses_missing_principal_before_starting_provider(tmp_path, monkeypatch, backend):
    import importlib
    import actor_identity
    module = importlib.import_module('executors.' + backend)
    monkeypatch.setattr(actor_identity, 'PRINCIPALS', tmp_path / 'missing.yaml')
    monkeypatch.setenv('DATACORE_ACTOR', 'worker')
    monkeypatch.setenv('DATACORE_NO_SPEND', '1')
    monkeypatch.setenv('DATACORE_POLICY_PRINCIPAL', 'forged')
    monkeypatch.setattr(module.shutil, 'which', lambda name: '/fake/' + name)
    monkeypatch.setattr(module, 'run_process', lambda *a, **k: pytest.fail('unregistered provider started'))
    executor = module.ClaudeCodeExecutor() if backend == 'claude_code' else module.OpenClawExecutor()
    result = executor.run('fixture task', cwd=tmp_path, actor='worker')
    assert result.error and 'no declared principal' in result.error


def test_hermes_dispatch_policy_errors_refuse_execution(monkeypatch):
    import types
    import executors.hermes_oneshot as wrapper
    import hermes_plugin
    plugins = types.SimpleNamespace(get_pre_tool_call_block_message=lambda *a, **kw: None)
    monkeypatch.setitem(__import__('sys').modules, 'hermes_cli', types.SimpleNamespace(plugins=plugins))
    monkeypatch.setattr(hermes_plugin, 'pre_tool_call', lambda **kw: {'action': 'block', 'message': 'denied'})
    wrapper.install_policy_guard()
    assert plugins.get_pre_tool_call_block_message('terminal', {}) == 'denied'
    def broken(**kwargs):
        raise RuntimeError('broken guard')
    monkeypatch.setattr(hermes_plugin, 'pre_tool_call', broken)
    wrapper.install_policy_guard()
    assert 'refused' in plugins.get_pre_tool_call_block_message('terminal', {})


def test_openclaw_gateway_runs_a_fresh_session_in_the_dispatched_workspace(tmp_path, monkeypatch, declared_executor):
    import json
    import subprocess
    import executors.openclaw as module
    monkeypatch.setenv('DATACORE_NO_SPEND', '1')
    monkeypatch.setenv('DATACORE_ACTOR', 'worker')
    monkeypatch.setattr(module.shutil, 'which', lambda name: '/fake/openclaw')
    calls = []
    def run(command, **kwargs):
        path = command[command.index('--message-file') + 1]
        calls.append(dict(command=command, sent=open(path, encoding='utf-8').read(), **kwargs))
        env = {'runId': 'r', 'status': 'ok', 'summary': 'completed',
               'result': {'payloads': [{'text': 'done ◇'}], 'meta': {'agentMeta': {'model': 'gpt-6-astra'}}}}
        return subprocess.CompletedProcess(command, 0, json.dumps(env), '')
    monkeypatch.setattr(module, 'run_process', run)
    result = module.OpenClawGatewayExecutor().run('the task', cwd=tmp_path)
    assert result.error is None and result.text == 'done ◇' and result.model == 'gpt-6-astra'
    cmd = calls[0]['command']
    assert cmd[1:4] == ['agent', '--agent', 'main'] and 'exec' not in cmd
    assert cmd[cmd.index('--session-key') + 1].startswith('agent:main:dispatch-')
    sent = calls[0]['sent']
    assert str(tmp_path) in sent and sent.endswith('the task') and 'input' not in calls[0]
    module.OpenClawGatewayExecutor().run('again', cwd=tmp_path)
    assert calls[1]['command'][cmd.index('--session-key') + 1] != cmd[cmd.index('--session-key') + 1], "one session per run"

    def failing(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, json.dumps({'status': 'error', 'summary': 'gateway unavailable'}), '')
    monkeypatch.setattr(module, 'run_process', failing)
    bad = module.OpenClawGatewayExecutor().run('x', cwd=tmp_path)
    assert bad.error and 'gateway unavailable' in bad.error


def _claimed_space(tmp_path, holder):
    space = tmp_path / '2-space'
    (space / '.datacore').mkdir(parents=True)
    (space / '.datacore' / 'ledger-phase').write_text('taskledger\n')
    led = taskledger.Ledger(space, 'owner@host')
    tid = led.add('A task', hops=2)
    if holder:
        taskledger.Ledger(space, holder).claim(tid)
    return space, tid


class GuardedExecutor(Executor):
    name = 'guarded-test'

    def _invoke(self, prompt, timeout_s):
        return self._execution_env()['DATACORE_HOPS'], 0


@pytest.mark.parametrize('holder', [None, 'someone@host'])
def test_executor_runs_a_task_only_for_the_actor_holding_its_claim(tmp_path, monkeypatch, declared_executor, holder):
    """The executor's own guard, read from the task ledger: no claim, or another actor's, is refused."""
    monkeypatch.setenv('DATACORE_NO_SPEND', '1')
    space, tid = _claimed_space(tmp_path, holder)
    result = GuardedExecutor().run('x', cwd=tmp_path, space=space, item=tid, actor='worker')
    assert result.error and 'claim' in result.error


def test_the_claim_holder_runs_with_its_delegation_depth(tmp_path, monkeypatch, declared_executor):
    monkeypatch.setenv('DATACORE_NO_SPEND', '1')
    space, tid = _claimed_space(tmp_path, 'worker@box')
    result = GuardedExecutor().run('x', cwd=tmp_path, space=space, item=tid, actor='worker')
    assert result.error is None
    assert result.text == '3', 'recorded hops plus one'
