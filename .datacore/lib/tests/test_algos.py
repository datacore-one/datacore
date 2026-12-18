"""TDD contract tests for all core CS algorithms in .datacore/lib/algos/."""
from __future__ import annotations

import ast
import datetime as dt
import random
import sys
from pathlib import Path

import pytest

LIB_DIR = Path(__file__).resolve().parents[1]
if str(LIB_DIR) not in sys.path:
    sys.path.insert(0, str(LIB_DIR))


def test_hlc_monotonicity_causal_merge_and_content_addressed_snapshot() -> None:
    from algos.hlc import HLC, Snapshot, replay_with_snapshot, tip_digest

    c1 = HLC.zero("alice@host1")
    t1 = c1.tick(now_ms=1000)
    # Physical clock jumps backward -> HLC still advances logically
    t2 = t1.tick(now_ms=900)
    assert t2 > t1 and t2.pt_ms == 1000 and t2.lc == 1

    # Remote clock ahead of local clock -> receive dominates both
    remote = HLC(pt_ms=5000, lc=4, actor="bob@host2")
    t3 = t2.receive(remote, now_ms=1100)
    assert t3 > remote and t3 > t2 and t3.pt_ms == 5000 and t3.lc == 5
    assert HLC.parse(t3.format()) == t3

    # Content-addressed snapshots replay only tail delta
    events = [
        {"id": "t1", "seq": 1, "op": "set", "field": "state", "val": "TODO"},
        {"id": "t1", "seq": 2, "op": "set", "field": "state", "val": "NEXT"},
        {"id": "t1", "seq": 3, "op": "set", "field": "state", "val": "DONE"},
    ]
    reducer = lambda state, ev: {**state, ev["id"]: ev["val"]}
    snap = Snapshot(digest=tip_digest({"a": "h2"}), offset=2, state={"t1": "NEXT"})
    state, replayed = replay_with_snapshot(events, reducer, snapshot=snap)
    assert state == {"t1": "DONE"} and replayed == 1


def test_sync_fsm_merkle_tree_oid_and_all_six_states() -> None:
    from algos.sync_fsm import SyncAction, SyncInput, SyncState, classify_state, decide_sync

    # Merkle tree-OID O(1) short-circuit when unchanged and clean
    noop = decide_sync(SyncInput(
        ahead=0, behind=0, dirty=False, conflicted=False,
        head_tree_oid="abc123", last_synced_tree_oid="abc123",
    ))
    assert noop.state is SyncState.CLEAN and noop.action is SyncAction.NOOP

    assert classify_state(SyncInput(ahead=2, behind=0, dirty=False, conflicted=False)) is SyncState.AHEAD
    assert classify_state(SyncInput(ahead=0, behind=3, dirty=False, conflicted=False)) is SyncState.BEHIND
    assert classify_state(SyncInput(ahead=1, behind=1, dirty=False, conflicted=False)) is SyncState.DIVERGED
    assert classify_state(SyncInput(ahead=0, behind=0, dirty=True, conflicted=False)) is SyncState.DIRTY
    assert classify_state(SyncInput(ahead=0, behind=0, dirty=True, conflicted=True)) is SyncState.CONFLICT

    d_div = decide_sync(SyncInput(ahead=1, behind=2, dirty=False, conflicted=False))
    assert d_div.action is SyncAction.MERGE_AND_PUSH
    d_conf = decide_sync(SyncInput(ahead=0, behind=0, dirty=True, conflicted=True))
    assert d_conf.action is SyncAction.HOLD_FOR_HUMAN


def test_scheduler_min_heap_rrule_and_fencing_leases() -> None:
    from algos.scheduler import LeaseTable, PriorityQueue, ScheduledTask, next_occurrence

    pq = PriorityQueue()
    pq.push(ScheduledTask(task_id="t_low", priority=2, scheduled_ts=100, created_ts=1, overdue=False))
    pq.push(ScheduledTask(task_id="t_over", priority=3, scheduled_ts=200, created_ts=2, overdue=True))
    pq.push(ScheduledTask(task_id="t_high", priority=1, scheduled_ts=50, created_ts=3, overdue=False))
    assert [pq.pop().task_id for _ in range(3)] == ["t_over", "t_high", "t_low"]

    # RFC 5545 RRULE: last Friday of the month
    after = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.timezone.utc)
    nxt = next_occurrence("FREQ=MONTHLY;BYDAY=-1FR", after)
    assert nxt.date() == dt.date(2026, 12, 25)
    assert next_occurrence("+1w", after).date() == dt.date(2026, 12, 8)

    # Time-bounded leases with Kleppmann fencing tokens
    leases = LeaseTable()
    l1 = leases.acquire("task-1", holder="worker-a", now=100.0, ttl=10.0)
    assert l1 is not None and l1.fencing_token == 1
    assert leases.acquire("task-1", holder="worker-b", now=105.0, ttl=10.0) is None
    # Lease expires -> worker-b acquires with higher fencing token
    l2 = leases.acquire("task-1", holder="worker-b", now=115.0, ttl=10.0)
    assert l2 is not None and l2.fencing_token == 2
    # Stale zombie worker-a write is rejected!
    assert leases.validate_write("task-1", holder="worker-a", fencing_token=1, now=116.0) is False
    assert leases.validate_write("task-1", holder="worker-b", fencing_token=2, now=116.0) is True


def test_resilience_token_bucket_full_jitter_and_circuit_breaker() -> None:
    from algos.resilience import BreakerState, CircuitBreaker, TokenBucket, full_jitter_delay

    bucket = TokenBucket(capacity=2.0, refill_per_sec=1.0, tokens=2.0, updated_at=0.0)
    assert bucket.allow(1.0, now=0.0) is True
    assert bucket.allow(1.0, now=0.0) is True
    assert bucket.allow(1.0, now=0.0) is False
    assert bucket.allow(1.0, now=1.5) is True

    rng = random.Random(42)
    delays = [full_jitter_delay(attempt=3, base=1.0, cap=10.0, rng=rng) for _ in range(50)]
    assert all(0.0 <= d <= 8.0 for d in delays) and max(delays) > 0.0

    cb = CircuitBreaker(failure_threshold=2, recovery_timeout=30.0)
    assert cb.allow(now=0.0) is True
    cb.record_failure(now=1.0)
    cb.record_failure(now=2.0)
    assert cb.state is BreakerState.OPEN and cb.allow(now=10.0) is False
    assert cb.allow(now=35.0) is True and cb.state is BreakerState.HALF_OPEN
    cb.record_success()
    assert cb.state is BreakerState.CLOSED
    # Huge attempt must not raise OverflowError; out-of-order now must not rewind bucket
    assert 0.0 <= full_jitter_delay(attempt=2000, cap=30.0) <= 30.0
    assert bucket.allow(1.0, now=0.5) is False and bucket.updated_at == 1.5
    # Zero/negative shorthand interval rejected
    from algos.scheduler import next_occurrence
    import datetime as dt
    with pytest.raises(ValueError):
        next_occurrence("+0d", dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc))


def test_secrets_scan_aho_corasick_and_shannon_entropy() -> None:
    from algos.secrets_scan import AhoCorasick, find_high_entropy_tokens, shannon_entropy

    ac = AhoCorasick(["ghp_secret123456", "secret123", "AKIAIOSFODNN7EXAMPLE"])
    text = "token=ghp_secret123456 aws=AKIAIOSFODNN7EXAMPLE"
    hits = ac.search(text)
    assert {h.pattern for h in hits} == {"ghp_secret123456", "secret123", "AKIAIOSFODNN7EXAMPLE"}
    redacted = ac.redact(text)
    assert "ghp_secret123456" not in redacted and "AKIAIOSFODNN7EXAMPLE" not in redacted
    assert redacted.count("[REDACTED]") == 2
    # Partially overlapping secrets must be merged into a single redacted span (no unredacted tail)
    assert AhoCorasick(["abcdef", "defghi"]).redact("xabcdefghiY") == "x[REDACTED]Y"

    assert shannon_entropy("aaaaaaaaaaaa") == 0.0
    found = find_high_entropy_tokens("hello world key=a9X4kP2mQ8zL1vR7wN3cB5tY0uJ6")
    assert "a9X4kP2mQ8zL1vR7wN3cB5tY0uJ6" in found
    assert "hello" not in found


def test_dag_kahn_topological_sort_and_cycle_detection() -> None:
    from algos.dag import CycleError, topo_sort

    order = topo_sort({"app": ["core", "auth"], "auth": ["core"], "core": []})
    assert order == ["core", "auth", "app"]

    with pytest.raises(CycleError):
        topo_sort({"a": ["b"], "b": ["c"], "c": ["a"]})


def test_org_tree_3way_merge_clean_and_conflict() -> None:
    from algos.org_tree_merge import merge_org_trees

    base = "* TODO Task A\n:PROPERTIES:\n:ID: t1\n:OWNER: alice\n:END:\nline1\nline2\n"
    ours = "* NEXT Task A\n:PROPERTIES:\n:ID: t1\n:OWNER: alice\n:END:\nline1\nline2\nours-note\n"
    theirs = "* TODO Task A\n:PROPERTIES:\n:ID: t1\n:OWNER: bob\n:END:\nline1\nline2\n"
    merged, conflicts = merge_org_trees(base, ours, theirs)
    assert not conflicts
    assert "* NEXT Task A" in merged and ":OWNER: bob" in merged and "ours-note" in merged

    # True conflict when both sides change the same property differently
    ours_c = "* DONE Task A\n:PROPERTIES:\n:ID: t1\n:END:\n"
    theirs_c = "* CANCELLED Task A\n:PROPERTIES:\n:ID: t1\n:END:\n"
    _, conflicts2 = merge_org_trees(base, ours_c, theirs_c)
    assert len(conflicts2) == 1 and conflicts2[0].node_id == "t1"

    # Delete/modify conflict must preserve surviving modification and report conflict
    merged_dm, conflicts_dm = merge_org_trees(base, "", theirs)
    assert len(conflicts_dm) == 1 and ":OWNER: bob" in merged_dm

    # Add/add conflict when both sides add different nodes with the same :ID:
    add_o = "* TODO Ours\n:PROPERTIES:\n:ID: t2\n:END:\n"
    add_t = "* TODO Theirs\n:PROPERTIES:\n:ID: t2\n:END:\n"
    _, conflicts_aa = merge_org_trees("", add_o, add_t)
    assert len(conflicts_aa) == 1 and conflicts_aa[0].node_id == "t2"

    # Property deletion on theirs must remove the property (not leave ':OWNER: ')
    theirs_del_prop = "* TODO Task A\n:PROPERTIES:\n:ID: t1\n:END:\nline1\nline2\n"
    merged_dp, conflicts_dp = merge_org_trees(base, base, theirs_del_prop)
    assert not conflicts_dp and ":OWNER:" not in merged_dp

    # Heading level (stars) change on theirs must be preserved
    theirs_lvl = "** TODO Task A\n:PROPERTIES:\n:ID: t1\n:OWNER: alice\n:END:\nline1\nline2\n"
    merged_lvl, conflicts_lvl = merge_org_trees(base, base, theirs_lvl)
    assert not conflicts_lvl and merged_lvl.startswith("** TODO Task A")


def test_slo_multi_window_burn_rate_and_ewma() -> None:
    from algos.slo import AlertSeverity, EWMA, evaluate_burn_rate

    # 99% SLO -> error budget 1%; 20% error rate across short+long windows => 20x burn => PAGE
    r_page = evaluate_burn_rate(short_errors=20, short_total=100, long_errors=200, long_total=1000, slo_target=0.99)
    assert r_page.severity is AlertSeverity.PAGE

    # Single brief blip (short bad, long clean) => OK (no page spam!)
    r_blip = evaluate_burn_rate(short_errors=20, short_total=100, long_errors=20, long_total=10000, slo_target=0.99)
    assert r_blip.severity is AlertSeverity.OK

    ewma = EWMA(alpha=0.2, z_threshold=3.0, warmup=5)
    for x in (10.0, 10.2, 9.9, 10.1, 10.0, 9.8, 10.1):
        assert ewma.update(x).is_anomaly is False
    spike = ewma.update(50.0)
    assert spike.is_anomaly is True and spike.z_score > 3.0


def test_capability_tokens_ed25519_and_hmac_replay_and_expiry() -> None:
    from algos.capability import (
        CapabilityError,
        NonceRegistry,
        generate_ed25519_keypair,
        sign_ed25519,
        sign_hmac,
        verify_ed25519,
        verify_hmac,
    )

    priv, pub = generate_ed25519_keypair()
    tok = sign_ed25519(priv, actor="owner", action="git push origin main", scope="repo:core", expires_at=2000.0)
    nonces = NonceRegistry()
    claims = verify_ed25519(pub, tok, expected_action="git push origin main", expected_scope="repo:core", now=1500.0, nonces=nonces)
    assert claims.actor == "owner"

    # Replay rejected
    with pytest.raises(CapabilityError):
        verify_ed25519(pub, tok, expected_action="git push origin main", expected_scope="repo:core", now=1501.0, nonces=nonces)
    # Wrong action rejected (TOCTOU protection)
    with pytest.raises(CapabilityError):
        verify_ed25519(pub, tok, expected_action="rm -rf /", expected_scope="repo:core", now=1501.0)
    # Expired rejected
    with pytest.raises(CapabilityError):
        verify_ed25519(pub, tok, expected_action="git push origin main", expected_scope="repo:core", now=2500.0)

    # HMAC envelope roundtrip
    htok = sign_hmac(b"shared-secret-key", actor="owner", action="deploy", scope="prod", expires_at=2000.0)
    hclaims = verify_hmac(b"shared-secret-key", htok, expected_action="deploy", expected_scope="prod", now=1500.0)
    assert hclaims.actor == "owner"
    with pytest.raises(CapabilityError):
        verify_hmac(b"wrong-key", htok, expected_action="deploy", expected_scope="prod", now=1500.0)
    # Malformed signed claims (bool/NaN/non-string) fail closed as CapabilityError
    import base64
    import hashlib
    import hmac as _hmac
    for bad_payload in (
        b'{"actor":"x","action_hash":"a","scope":"s","nonce":"n","expires_at":true}',
        b'{"actor":"x","action_hash":"a","scope":"s","nonce":"n","expires_at":NaN}',
        b'{"actor":"x","action_hash":123,"scope":"s","nonce":"n","expires_at":9999.0}',
        b'{"actor":"x","action_hash":"a","scope":"s","nonce":"","expires_at":9999.0}',
    ):
        bad_sig = _hmac.new(b"k", bad_payload, hashlib.sha256).digest()
        bad_tok = f"hs256.{base64.urlsafe_b64encode(bad_payload).decode()}.{base64.urlsafe_b64encode(bad_sig).decode()}"
        with pytest.raises(CapabilityError):
            verify_hmac(b"k", bad_tok, expected_action="deploy", expected_scope="prod", now=1.0)


def test_live_wiring_secret_redact_taskledger_and_gitsync(tmp_path: Path) -> None:
    import subprocess
    import gitsync
    import secret_redact
    import taskledger as tl
    from algos.sync_fsm import SyncAction

    # 1. secret_redact Aho-Corasick + Shannon entropy live wiring
    out = secret_redact.redact(
        "custom=MY_CUSTOM_LITERAL_SECRET_99 unknown=a9X4kP2mQ8zL1vR7wN3cB5tY0uJ6",
        known_secrets=["MY_CUSTOM_LITERAL_SECRET_99"],
        redact_high_entropy=True,
    )
    assert "MY_CUSTOM_LITERAL_SECRET_99" not in out
    assert "a9X4kP2mQ8zL1vR7wN3cB5tY0uJ6" not in out
    assert out.count(secret_redact.MARK) == 2

    # 2. taskledger content-addressed snapshot live wiring
    space = tmp_path / "space"
    space.mkdir()
    led = tl.Ledger(space, "owner@dev")
    led.add("Ship algorithms")
    s1, p1, snap1 = tl.state_with_snapshot(space)
    assert not p1 and len(s1) == 1
    s2, p2, snap2 = tl.state_with_snapshot(space, snapshot=snap1)
    assert not p2 and s2 == s1 and snap2.digest == snap1.digest
    # Mutating returned state must not corrupt cached snapshot
    s2.clear()
    s2_again, _, _ = tl.state_with_snapshot(space, snapshot=snap1)
    assert len(s2_again) == 1
    led.add("Second task")
    s3, p3, snap3 = tl.state_with_snapshot(space, snapshot=snap2)
    assert not p3 and len(s3) == 2 and snap3.digest != snap2.digest
    # Corrupted ledger line must NOT cache a problem-free snapshot
    (space / "ledger" / "owner@dev.jsonl").write_text("not-json\n", encoding="utf-8")
    _, p_bad, snap_bad = tl.state_with_snapshot(space, snapshot=snap3)
    assert p_bad and snap_bad is None

    # 3. gitsync Merkle tree-OID + 6-state FSM live wiring
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    oid = gitsync.tree_oid(repo)
    assert len(oid) == 40
    # Unpushed local commit -> AHEAD -> PUSH; dirty file -> DIRTY -> COMMIT_AND_SYNC
    assert gitsync.plan_sync(repo, "main").action is SyncAction.PUSH
    (repo / "b.txt").write_text("dirty\n", encoding="utf-8")
    assert gitsync.plan_sync(repo, "main").action is SyncAction.COMMIT_AND_SYNC


def test_algos_package_zero_monoliths_strict_mccabe() -> None:
    algos_dir = LIB_DIR / "algos"
    assert algos_dir.is_dir()
    for py in sorted(algos_dir.glob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                assert span <= 50, f"{py.name}:{node.name} span={span} > 50"
                cc = 1 + sum(
                    (max(len(n.values) - 1, 1) if isinstance(n, ast.BoolOp)
                     else (1 + len(n.ifs) if isinstance(n, ast.comprehension) else 1))
                    for n in ast.walk(node)
                    if n is not node and isinstance(
                        n, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.With, ast.AsyncWith, ast.BoolOp, ast.comprehension)
                    )
                )
                assert cc <= 10, f"{py.name}:{node.name} strict mccabe={cc} > 10"
