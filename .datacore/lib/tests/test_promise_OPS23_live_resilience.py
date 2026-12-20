"""The real runner must bound retries and use the installed resilience primitives."""

import sys
import shutil
from pathlib import Path
import pytest
import json
import time

ROOT = Path(__file__).resolve().parents[3]
DEV_TESTS = ROOT / ".datacore" / "modules" / "dev" / "tests"
DEV_LIB = ROOT / ".datacore" / "modules" / "dev" / "lib"
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
if str(DEV_TESTS) not in sys.path:
    sys.path.append(str(DEV_TESTS))
from _promise_live import Install, LIB
import _promise_runner_boundary  # noqa: E402
if not (_promise_runner_boundary.LIB / "principals_check.py").is_file() and (DEV_LIB / "principals_check.py").is_file():
    _promise_runner_boundary.LIB = DEV_LIB
from _promise_runner_boundary import RunnerBoundary  # noqa: E402


def copy_resilience(i, addition):
    copied = i.home / 'fault-injected-lib'
    shutil.copytree(LIB / 'algos', copied / 'algos', ignore=shutil.ignore_patterns('__pycache__'))
    source = copied / 'algos/resilience.py'
    source.write_text(source.read_text() + '\n' + addition)
    i.env['PYTHONPATH'] = str(copied) + ':' + str(LIB)


@pytest.mark.parametrize('boundary', ['TokenBucket', 'CircuitBreaker'])
def test_actual_cli_denied_admission_prevents_external_side_effects(tmp_path, boundary):
    r = RunnerBoundary(tmp_path)
    first = r.add('Admitted control')
    r.run()
    assert r.calls() == [first]
    later = r.add('Denied external work')
    copy_resilience(r.install, f'{boundary}.allow = lambda *args, **kwargs: False\n')
    r.run()
    r.run()
    assert r.calls() == [first], (boundary, 'denied admission still launched the actual external executable')
    task = r.install.state(r.space)[0][later]
    assert task['state'] == 'NEXT' and not task.get('failures') and not task.get('attempt')


@pytest.mark.parametrize('refill_elapsed,permitted', [(0.0, 1), (1.0, 2)])
def test_actual_cli_consumes_a_bounded_bucket_and_uses_its_refill(tmp_path, refill_elapsed, permitted):
    r = RunnerBoundary(tmp_path)
    ids = [r.add(f'Rate-bound work {n}') for n in range(3)]
    decisions = r.install.home / 'token-decisions.jsonl'
    # Fault-inject the existing primitive's constructor/time seam, not a
    # fictional product setting. Keep its actual debit/refill implementation.
    # Time advances once after the first real external execution.
    copy_resilience(r.install, f'''_token_init = TokenBucket.__init__
_token_allow = TokenBucket.allow
def _bounded_init(self, *args, **kwargs):
    _token_init(self, capacity=1, refill_per_sec=1, tokens=1, updated_at=0)
def _observed_allow(self, cost=1.0, *, now):
    import json
    from pathlib import Path
    unit=cost if cost > 0 else 1
    previous=getattr(self, '_promise_unit', None)
    if previous is None:
        self.capacity=self.tokens=self.refill_per_sec=unit
    elif previous != unit:
        # Preserve the remaining fraction when a caller's cost units vary.
        self.capacity*=unit/previous
        self.tokens*=unit/previous
        self.refill_per_sec*=unit/previous
    self._promise_unit=unit
    calls=Path({str(r.calls_file)!r})
    count=len(calls.read_text().splitlines()) if calls.exists() else 0
    clock={refill_elapsed} * min(count, 1)
    allowed=_token_allow(self, cost, now=clock)
    with Path({str(decisions)!r}).open('a') as out:
        out.write(json.dumps({{'cost':cost,'now':clock,'allow':allowed,'tokens':self.tokens}})+'\\n')
    return allowed
TokenBucket.__init__ = _bounded_init
TokenBucket.allow = _observed_allow
''')
    probe = r.install.py('import json; from algos.resilience import TokenBucket; '
                         't=TokenBucket(99,99,99,0); print(json.dumps([t.allow(now=0),t.allow(now=0)]))')
    assert json.loads(probe.stdout) == [True, False], 'bounded primitive fixture did not consume its token'
    assert len([json.loads(line) for line in decisions.read_text().splitlines()]) == 2
    decisions.unlink()
    r.run()
    assert r.calls() == ids[:permitted], ('live caller did not respect token consumption/refill', r.calls())
    assert decisions.exists(), 'live caller never consulted its token bucket'
    observed = [json.loads(line) for line in decisions.read_text().splitlines()]
    assert sum(row['allow'] for row in observed) == permitted
    assert all(row['cost'] > 0 for row in observed), 'external calls were charged zero tokens'
    assert any(not row['allow'] for row in observed), 'exhaustion was never observed'
    if refill_elapsed:
        assert any(row['now'] == 1 and row['allow'] for row in observed), 'elapsed time did not refill admission'
    state = r.install.state(r.space)[0]
    for tid in ids[permitted:]:
        assert state[tid]['state'] == 'NEXT' and not state[tid].get('attempt') and not state[tid].get('failures')


@pytest.mark.parametrize('delay', [0.0, 1.0])
def test_live_retry_honors_selected_jitter_before_another_external_call(tmp_path, delay):
    r = RunnerBoundary(tmp_path)
    tid = r.add('Retry after failed acceptance')
    r.install.ledger(r.space, 'set', tid, 'check=exit 1')
    chosen = r.install.home / 'selected-delays.jsonl'
    copy_resilience(r.install, f'''def full_jitter_delay(*args, **kwargs):
    import json,time
    from pathlib import Path
    with Path({str(chosen)!r}).open('a') as out:
        out.write(json.dumps({{'selected_at':time.monotonic(),'delay':{delay}}})+'\\n')
    return {delay}
''')
    r.install.py('from algos.resilience import full_jitter_delay; full_jitter_delay(1)')
    assert json.loads(chosen.read_text())['delay'] == delay
    chosen.unlink()
    # Selection at failure or retry is valid; observe both boundaries.
    r.run()
    assert r.calls() == [tid]
    assert r.install.state(r.space)[0][tid]['failures'] == 1
    r.install.ledger(r.space, 'set', tid, f'check=test -s 0-inbox/{tid}.txt')
    r.run()
    assert chosen.exists(), 'actual retry never requested its jitter delay'
    selected = [row for line in chosen.read_text().splitlines()
                if (row := json.loads(line))['selected_at'] >= r.call_records()[0]['at']]
    assert selected, 'no jitter decision followed the failed attempt'
    deadline = selected[0]['selected_at'] + delay
    if r.calls() == [tid]:
        # A caller may persist a deadline rather than sleep in the process.
        time.sleep(max(0, deadline - time.monotonic()) + 0.05)
        r.run()
    assert r.calls() == [tid, tid], 'bounded retry never resumed or executed more than once'
    assert r.call_records()[1]['at'] >= deadline, 'jitter was called but its returned delay was ignored'
    assert r.install.state(r.space)[0][tid]['state'] == 'REVIEW'
    r.run()
    assert r.calls() == [tid, tid], 'restart duplicated the successful retry'


@pytest.mark.parametrize('failed_probe', [False, True])
def test_actual_cli_cooldown_one_probe_recovery_and_completed_work_survive_restart(tmp_path, failed_probe):
    r = RunnerBoundary(tmp_path)
    first = r.add('Quota refused first', 'A')
    probe = r.add('Recovery probe', 'B')
    later = [r.add(f'Later {n}', 'C') for n in range(2)]
    r.answer('quota', cost=0)
    r.run()
    assert r.calls() == [first] and r.blocked()
    r.run()
    assert r.calls() == [first], 'restart bypassed the active cooldown'
    r.expire_quiet_interval()
    r.answer('quota' if failed_probe else 'success')
    r.run()
    assert r.calls() == [first, probe], 'half-open probe admitted a whole batch'
    if failed_probe:
        assert r.blocked(), 'failed probe did not close admission again'
        r.run()
        assert r.calls() == [first, probe]
        r.expire_quiet_interval()
        r.answer()
        r.run()
        assert r.calls() == [first, probe, later[0]], 'recovery probe admitted more than one task'
    assert not r.blocked(), 'successful probe did not restore admission'
    r.answer()
    r.run()
    expected = [first, probe, *later]
    assert r.calls() == expected
    state = r.install.state(r.space)[0]
    held = {first, probe} if failed_probe else {first}
    for tid in expected:
        assert not state[tid].get('failures')
        if tid in held:
            assert state[tid]['state'] == 'NEXT' and state[tid]['attempt']
        else:
            assert state[tid]['state'] == 'REVIEW'
            assert (r.space / '0-inbox' / f'{tid}.txt').read_text() == 'Saved result for ' + tid
            r.install.ledger(r.space, 'set', tid, 'state=DONE', writer='owner@fixture')
    r.run()
    assert r.calls() == expected, 'a fresh runner duplicated completed or held work'


@pytest.mark.parametrize("boundary", ["TokenBucket", "CircuitBreaker"])
def test_live_executor_obeys_the_component_admission_decision(tmp_path, boundary):
    i = Install(tmp_path)
    space = i.repo()
    first = i.add(space, "Allowed report")
    assert [c["id"] for c in i.run([space])["calls"]] == [first]
    next_task = i.add(space, "Blocked report")
    copied = i.home / "mutant-lib"
    copied.mkdir()
    shutil.copytree(LIB / "algos", copied / "algos", ignore=shutil.ignore_patterns("__pycache__"))
    source = copied / "algos/resilience.py"
    source.write_text(source.read_text() + f"\n{boundary}.allow = lambda *args, **kwargs: False\n")
    i.env["PYTHONPATH"] = str(copied) + ":" + str(LIB)
    first_block = i.run([space])
    restarted = i.run([space])
    assert not first_block["calls"] and not restarted["calls"], (
        boundary, "live execution ignored a denied admission", first_block["calls"], restarted["calls"]
    )
    assert i.state(space)[0][next_task].get("failures", 0) == 0


def test_failing_external_work_is_bounded_across_restart(tmp_path):
    i = Install(tmp_path)
    s = i.repo()
    ids = [i.add(s, f"Work {n}", priority="A" if n == 0 else "C") for n in range(5)]
    r = i.run(
        [s],
        limit=2,
        answers={
            "Work 0": {
                "outcome": "limit",
                "output": "usage limit resets tomorrow",
                "artifact": False,
            }
        },
    )
    assert len(r["calls"]) == 1 and r["calls"][0]["id"] == ids[0]
    again = i.run([s], limit=2)
    assert not again["calls"], "restart lost the backoff"
    calls = {n for p, n in r["trace"] if p == "algos/resilience.py"}
    assert {"allow", "full_jitter_delay", "record_failure"} <= calls, (
        "runner bypasses token budget, jitter or circuit transitions",
        calls,
    )


def test_budget_refill_jitter_and_circuit_recovery_bound_external_calls(tmp_path):
    i = Install(tmp_path)
    p = i.py("""import random,subprocess,sys
from algos.resilience import TokenBucket,CircuitBreaker,full_jitter_delay,BreakerState
bucket=TokenBucket(capacity=2,refill_per_sec=1,tokens=2,updated_at=0)
breaker=CircuitBreaker(failure_threshold=2,recovery_timeout=5)
attempts=[]
def call(now,code):
    if not breaker.allow(now=now) or not bucket.allow(now=now): return False
    attempts.append(now)
    p=subprocess.run([sys.executable,'-c',f'raise SystemExit({code})'])
    if p.returncode: breaker.record_failure(now=now)
    else: breaker.record_success()
    return True
assert call(0,1) and call(0,1)
assert breaker.state==BreakerState.OPEN and not call(4,0)
assert call(5,0) and breaker.state==BreakerState.CLOSED
assert call(5,0) and not call(5,0)
assert call(6,0)
assert attempts==[0,0,5,5,6]
rng=random.Random(107)
delays=[full_jitter_delay(n,base=.5,cap=3,rng=rng) for n in range(50)]
assert all(0<=d<=min(3,.5*2**n) for n,d in enumerate(delays))
assert len(set(delays))>10, 'jitter collapsed to a constant'
print('bounded and recovered')
""")
    assert p.stdout.strip() == "bounded and recovered"
