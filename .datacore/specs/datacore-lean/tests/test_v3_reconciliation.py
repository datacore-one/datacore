"""Executable witnesses for the three reconciled models; no live credentials/I/O."""
import io
from contextlib import nullcontext, redirect_stdout, redirect_stderr
from itertools import product
from types import SimpleNamespace

from cred_broker import manager_ops
from context import compose
import tool_policy


def test_broker_cache_hit_and_verdict_branches(monkeypatch):
    monkeypatch.setattr(manager_ops, "cred_lock", lambda _: nullcontext())
    monkeypatch.setattr(manager_ops, "verify_cache_store", lambda *a, **k: None)
    monkeypatch.setattr(manager_ops, "fleet_hint", lambda *a: "fixture")
    for strict, no_verify, cached, verdict in product(
        (False, True), (False, True), (False, True), ("ok", "FAIL", "n-a")
    ):
        calls = []
        ca = SimpleNamespace(
            _entry=lambda _: {"id": "fixture"},
            get_value=lambda *a, **k: "FAKE",
            _var_for=lambda *a: "FIXTURE",
            verify_value=lambda *a, **k: (calls.append(1) or (verdict, "fixture")),
            CredentialNotIndexed=KeyError, CredentialUnresolvable=FileNotFoundError,
        )
        monkeypatch.setattr(manager_ops, "verify_cache_hit", lambda *a: cached)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = manager_ops.run_get(ca, "fixture", strict=strict, no_verify=no_verify)
        probed = not no_verify and not cached
        expected = 1 if probed and verdict == "FAIL" else (
            3 if probed and verdict == "n-a" and strict else 0
        )
        assert rc == expected
        assert bool(calls) == probed
        assert bool(out.getvalue()) == (rc == 0)
        assert (manager_ops.NA_NOTICE_PREFIX in err.getvalue()) == (
            probed and verdict == "n-a" and not strict
        )


def test_broker_cache_ttl_and_binding(monkeypatch):
    monkeypatch.setattr(manager_ops, "verify_cache_ttl", lambda: 10)
    monkeypatch.setattr(manager_ops.time, "time", lambda: 100)
    slot, digest = manager_ops.verify_cache_key("fixture", "FIXTURE", "FAKE")
    for stamp, expected in ((101, False), (100, True), (91, True), (90, False)):
        monkeypatch.setattr(manager_ops, "verify_cache_load", lambda: {
            slot: {"sha256": digest, "verified_at": stamp}
        })
        assert manager_ops.verify_cache_hit("fixture", "FIXTURE", "FAKE") == expected
        assert not manager_ops.verify_cache_hit("fixture", "OTHER", "FAKE")
        assert not manager_ops.verify_cache_hit("fixture", "FIXTURE", "CHANGED")


def test_hook_composes_all_three_gates_and_closes_on_exception(monkeypatch):
    monkeypatch.setattr(tool_policy, "context_from_env", lambda _: {})
    monkeypatch.setattr(tool_policy, "_normalize_calls", lambda *a, **k: [("Read", {})])
    names = ("_check_containment", "_check_unified_policy", "_check_effect_policy")
    for denied in product((False, True), repeat=3):
        calls = []
        for i, name in enumerate(names):
            def gate(*a, i=i, **k):
                calls.append(i)
                return {"denied": i} if denied[i] else None
            monkeypatch.setattr(tool_policy, name, gate)
        result = tool_policy.evaluate_hook({"tool_name": "Read"}, env={}, record=False)
        first = next((i for i, d in enumerate(denied) if d), None)
        assert result == (None if first is None else {"denied": first})
        assert calls == list(range(3 if first is None else first + 1))
    def broken(*a, **k):
        raise ValueError("fixture")
    monkeypatch.setattr(tool_policy, names[0], broken)
    result = tool_policy.evaluate_hook({"tool_name": "Read"}, env={}, record=False)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_every_selected_context_output_checked_before_write(tmp_path, monkeypatch):
    outputs = [tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md"]
    layers = [tmp_path / "CLAUDE.local.md"]
    for denied in product((False, True), repeat=2):
        seen = []
        def private(out):
            seen.append(out)
            return "refused" if denied[outputs.index(out)] else None
        refusal = compose._check_output_refusals(outputs, layers, "CLAUDE", private, lambda *a: None)
        assert bool(refusal) == any(denied)
        assert seen == (outputs[:1] if denied[0] else outputs)
    # Actual rebuild: a later output's refusal must prevent the first write.
    layers[0].write_text("fixture private content")
    monkeypatch.setattr(compose, "_twin_would_be_tracked", lambda _: None)
    ok, _ = compose.rebuild_context(
        tmp_path, emit=["AGENTS"],
        untracked_fn=lambda out: "refused" if out == outputs[1] else None,
        shared_fn=lambda *a: None,
    )
    assert not ok and not any(out.exists() for out in outputs)
