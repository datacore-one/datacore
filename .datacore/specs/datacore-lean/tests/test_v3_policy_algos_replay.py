"""Live-code correspondence and counterexample replays; never contacts a network."""
from __future__ import annotations

import itertools
import json
from pathlib import Path
import subprocess
import sys

import pytest

LIB = Path(__file__).resolve().parents[3] / "lib"
sys.path.insert(0, str(LIB))

from algos.capability import CapabilityError, NonceRegistry, _check_claims, hash_action
from algos.dag import CycleError, topo_sort
from algos.hlc import HLC
from algos.resilience import BreakerState, CircuitBreaker
from algos.scheduler import LeaseTable
from policy import loader, policy_engine as pe, shell_ast


def host_rules():
    return [pe.Rule("restricted", "fixture", tools=("Bash",), restricted_hosts=("blocked.invalid",)),
            pe.Rule("allow", "fixture", effect="ALLOW", tools=("Bash",))]


def test_hlc_correspondence_exhaustive_small_integers():
    cases = 0
    for ap, ac, bp, bc, wall in itertools.product(range(-1, 3), repeat=5):
        a, b = HLC(ap, ac, "a"), HLC(bp, bc, "b")
        tick = a.tick(wall)
        receive = a.receive(b, wall)
        assert tick > a and tick.pt_ms >= wall
        assert receive > a and receive > b and receive.pt_ms >= wall
        assert HLC.parse(receive.format()) == receive
        cases += 1
    assert cases == 1024


def test_lease_renewal_fences_previous_holder_and_token():
    table = LeaseTable()
    first = table.acquire("t", holder="a", now=0, ttl=10)
    assert first and first.fencing_token == 1
    assert table.acquire("t", holder="b", now=9, ttl=10) is None
    renewed = table.acquire("t", holder="a", now=5, ttl=10)
    assert renewed and renewed.fencing_token > first.fencing_token
    assert not table.validate_write("t", holder="a", fencing_token=first.fencing_token, now=6)
    assert table.validate_write("t", holder="a", fencing_token=renewed.fencing_token, now=6)
    assert not table.validate_write("t", holder="a", fencing_token=renewed.fencing_token, now=15)
    next_lease = table.acquire("t", holder="b", now=15, ttl=10)
    assert next_lease and next_lease.fencing_token > renewed.fencing_token


def claim_payload(expiry=10):
    # Claims are already authenticated at _check_claims' API boundary.
    return json.dumps(dict(actor="fixture", action_hash=hash_action("write fixture"),
                           scope="fixture", expires_at=expiry, nonce="fixture-nonce")).encode()


def verify_claims(payload, nonces, **overrides):
    args = dict(expected_action="write fixture", expected_scope="fixture", now=10, nonces=nonces)
    args.update(overrides)
    return _check_claims(payload, **args)


def test_nonce_replay_rejected_after_registry_reopen(tmp_path):
    path = tmp_path / "nonce.sqlite"
    assert verify_claims(claim_payload(), NonceRegistry(db_path=path)).nonce == "fixture-nonce"
    with pytest.raises(CapabilityError, match="already consumed"):
        verify_claims(claim_payload(), NonceRegistry(db_path=path))


def test_nonce_store_failure_and_bad_contract_refused():
    class FailedStore:
        def consume(self, nonce):
            raise OSError("fixture persistence error")
    class WrongReturnStore:
        def consume(self, nonce):
            return True
    for store in [FailedStore(), WrongReturnStore()]:
        with pytest.raises(CapabilityError):
            verify_claims(claim_payload(), store)


def test_capability_scope_action_expiry_and_opt_in_replay_boundary():
    for overrides in [dict(expected_scope="other"), dict(expected_action="other"), dict(now=11)]:
        with pytest.raises(CapabilityError):
            verify_claims(claim_payload(), None, **overrides)
    # Existing API intentionally permits omitted registry and exact expiry.
    one = verify_claims(claim_payload(), None)
    two = verify_claims(claim_payload(), None)
    assert one == two


def test_breaker_single_recovery_probe_and_reset():
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=5)
    breaker.record_failure(now=0)
    assert breaker.state == BreakerState.CLOSED
    breaker.record_failure(now=10)
    assert not breaker.allow(now=14)
    assert breaker.allow(now=15)
    assert not breaker.allow(now=16)
    breaker.record_failure(now=17)
    assert breaker.state == BreakerState.OPEN and breaker.opened_at == 17
    assert not breaker.allow(now=21)
    assert breaker.allow(now=22)
    breaker.record_success()
    assert breaker.state == BreakerState.CLOSED and breaker.failures == 0


@pytest.mark.parametrize("mask", range(512))
def test_dag_all_three_vertex_graphs(mask):
    nodes = ("0", "1", "2")
    deps = {n: [d for d in nodes if mask & (1 << (3 * int(n) + int(d)))] for n in nodes}
    valid = [order for order in itertools.permutations(nodes)
             if all(order.index(d) < order.index(n) for n in nodes for d in deps[n])]
    if not valid:
        with pytest.raises(CycleError):
            topo_sort(deps)
    else:
        assert tuple(topo_sort(deps)) == min(valid)


def test_dag_materializes_iterators_and_includes_dependency_only_nodes():
    assert topo_sort({"a": iter(["z", "z"])}) == ["z", "a"]


def test_policy_all_effect_combinations_and_capability_exclusion():
    for length in range(5):
        for effects in itertools.product(("ALLOW", "ASK", "DENY"), repeat=length):
            rules = [pe.Rule(str(i), "fixture", effect=e) for i, e in enumerate(effects)]
            for default in ("ALLOW", "ASK", "DENY", "INVALID"):
                result = pe.evaluate(pe.Action("fixture"), rules, default)
                expected = max(effects, key=pe.EFFECT_RANK.get) if effects else (
                    default if default in pe.EFFECT_RANK else "DENY")
                assert result.effect == expected
    cap = pe.Rule("cap", "fixture", layer="capability", effect="ALLOW")
    assert pe.evaluate(pe.Action("fixture"), [cap]).effect == "DENY"


def test_loader_refuses_duplicate_keys_and_invalid_effect(tmp_path):
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    policy = policy_dir / "fixture.yaml"
    for text in ["rules:\n  - id: fixture\n    effect: ALLOW\n    effect: DENY\n",
                 "rules:\n  - id: fixture\n    effect: INVALID\n"]:
        policy.write_text(text)
        with pytest.raises(loader.PolicyLoadError):
            loader.load_all(tmp_path)


def test_literal_and_nested_shell_targets_are_restricted():
    for command in ["ssh blocked.invalid", "sudo -u nobody ssh blocked.invalid",
                    "env -S 'ssh blocked.invalid'", "bash -c 'ssh blocked.invalid'",
                    "echo x | ssh blocked.invalid", "echo $(ssh blocked.invalid)",
                    "ssh -o HostName=blocked.invalid safe.invalid"]:
        assert pe.evaluate(pe.Action("Bash", command=command), host_rules()).effect == "DENY"
    assert pe.evaluate(pe.Action("Bash", command='ssh "unterminated'), host_rules()).effect == "DENY"


def dynamic_host_replay(tmp_path):
    fake = tmp_path / "ssh"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    fake.chmod(0o700)
    # Absolute env/sh binaries and PATH containing only our fake ssh. No network.
    run = subprocess.run(["/usr/bin/env", "HOST=blocked.invalid", "/bin/sh", "-c", 'ssh "$HOST"'],
                         env={"PATH": str(tmp_path)}, text=True, capture_output=True, timeout=5, check=True)
    command = "env HOST=blocked.invalid sh -c 'ssh \"$HOST\"'"
    extracted = shell_ast.extract_network_targets(shell_ast.extract_commands(command))
    verdict = pe.evaluate(pe.Action("Bash", command=command), host_rules())
    return run.stdout.strip(), extracted, verdict


def test_dynamic_host_counterexample_is_now_refused_without_network(tmp_path):
    actual, extracted, verdict = dynamic_host_replay(tmp_path)
    assert actual == "blocked.invalid"
    assert actual not in extracted
    assert verdict.effect == "DENY"


@pytest.mark.parametrize("command", ["curl http://[bad", "curl https://[::1", "curl http://[bogus]"])
def test_malformed_url_evaluation_returns_deny(command):
    decision = pe.evaluate(pe.Action("Bash", command=command), host_rules())
    assert decision.effect == "DENY"
    assert decision.rule_id == "core.shell_parse_error"
