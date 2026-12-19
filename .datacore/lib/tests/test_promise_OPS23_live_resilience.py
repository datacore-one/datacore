"""The real runner must bound retries and use the installed resilience primitives."""

import sys
import shutil
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _promise_live import Install, LIB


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
