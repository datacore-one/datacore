"""Tests for bin/fleet-hire: hiring an agent from a runtime template.

A hire is proposed (the exact payload, checked against the templates and the
licence cap), approved by the owner in the ledger (`approval.grant` bound to
that payload), and only then carried out: the controller records the hire as a
co-signed `item.create` (effect `agent.hire`) and runs the playbook steps. No
grant, an edited proposal, or one agent over the cap: nothing happens.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

K3S = Path(__file__).resolve().parents[1]
LIB = K3S.parent
sys.path.insert(0, str(LIB))


def load_tool():
    loader = importlib.machinery.SourceFileLoader("fleet_hire", str(K3S / "bin" / "fleet-hire"))
    spec = importlib.util.spec_from_loader("fleet_hire", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture
def values(tmp_path):
    v = tmp_path / "values.yaml"
    v.write_text(yaml.safe_dump({
        "maxAgents": 3,
        "runtimes": {"hermes": {"image": "agent-hermes:x"}, "openclaw": {"image": "agent-openclaw:x"}},
        "agents": {"tris": {"runtime": "hermes"}, "data": {"runtime": "openclaw"}},
    }))
    return v


SPEC = {"name": "scout", "runtime": "openclaw", "role": "research scout",
        "storage": "10Gi", "crontab": "*/30 * * * * true\n"}


def test_a_proposal_is_checked_against_templates_and_cap(values):
    fh = load_tool()
    payload = fh.propose(SPEC, values)
    assert payload["id"] == "hire-scout" and payload["effects"] == ["agent.hire"]
    assert payload["hire"]["runtime"] == "openclaw"
    with pytest.raises(fh.HireRefused, match="runtime"):
        fh.propose({**SPEC, "runtime": "nonesuch"}, values)
    with pytest.raises(fh.HireRefused, match="already"):
        fh.propose({**SPEC, "name": "tris"}, values)


def test_one_agent_over_the_licence_cap_is_refused(values):
    fh = load_tool()
    d = yaml.safe_load(values.read_text())
    d["agents"]["winston"] = {"runtime": "hermes"}
    values.write_text(yaml.safe_dump(d))
    with pytest.raises(fh.HireRefused, match="cap"):
        fh.propose(SPEC, values)


def test_the_agent_entry_is_rendered_from_the_proposal(values):
    fh = load_tool()
    entry = fh.agent_entry(fh.propose(SPEC, values)["hire"])
    assert entry == {"runtime": "openclaw", "running": False, "signingKeySecret": "scout-signing-key",
                     "signingKeyName": "scout.key", "storage": "10Gi", "crontab": "*/30 * * * * true\n"}


@pytest.mark.skipif(shutil.which("helm") is None, reason="helm not installed (as test_chart.py)")
def test_the_chart_refuses_more_agents_than_the_cap():
    chart = K3S / "chart" / "fleet"
    r = subprocess.run(["helm", "template", "fleet", str(chart), "-f", str(K3S / "tests/fixtures/values-runtimes.yaml"),
                        "--set", "maxAgents=1"], capture_output=True, text=True)
    assert r.returncode != 0 and "maxAgents" in r.stderr


def test_running_the_controller_is_a_cosign_effect_for_an_agent():
    import tool_policy
    effects = tool_policy.load_effects(LIB.parent / "config" / "tool_effects.yaml")
    for cmd in ("fleet-hire hire --proposal p.json", "python3 bin/fleet-hire retire --proposal p.json",
                "helm upgrade fleet chart/fleet -n firm -f values.yaml"):
        assert "agent.hire" in tool_policy.classify("Bash", {"command": cmd}, effects), cmd
    assert "agent.hire" not in tool_policy.classify("Bash", {"command": "fleet-hire propose spec.yaml"}, effects)
    policy = yaml.safe_load((LIB.parent / "config" / "approvals_policy.yaml").read_text())
    assert {"agent.hire", "agent.retire"} <= set(policy["cosign_effects"]) <= set(policy["known_effects"])


@pytest.mark.parametrize("step", ["find_grant", "record"])
def test_no_hire_without_the_signed_grant_mechanism(tmp_path, values, monkeypatch, step):
    """The owner's signed grant lived in the old ledger (deleted 2026-12-06). Until the owner decides how a hire
    is approved now, hiring and retiring stop before anything is recorded or started."""
    monkeypatch.setitem(sys.modules, "ledger", None)  # another checkout on this host may still carry it
    for name in [m for m in sys.modules if m.startswith("ledger.")]:
        monkeypatch.delitem(sys.modules, name)
    fh = load_tool()
    args = (tmp_path, "winston", fh.propose(SPEC, values)) if step == "record" else (tmp_path, fh.propose(SPEC, values))
    with pytest.raises(ModuleNotFoundError, match="ledger"):
        getattr(fh, step)(*args)
    assert [p.name for p in tmp_path.iterdir()] == ["values.yaml"]
