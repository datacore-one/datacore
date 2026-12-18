"""The real runner must bound retries and use the installed resilience primitives."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install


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
