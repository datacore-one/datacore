"""Tests for v3 delegation_fleet_exercise (taskledger + approvals_policy + AGT-13)."""
from __future__ import annotations

import datetime
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import actor_identity  # noqa: E402
import approvals_policy  # noqa: E402
import delegation_fleet_exercise as ex  # noqa: E402
import roster  # noqa: E402
import taskledger as L  # noqa: E402


def _init_space(tmp_path: Path) -> Path:
    space = tmp_path / "space"
    space.mkdir()
    for args in (
        ["init", "-q"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
    ):
        subprocess.run(["git", "-C", str(space), *args], check=True)
    (space / "README.md").write_text("drill fixture\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(space), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(space), "commit", "-q", "-m", "init"], check=True)
    return space


def _patch_env(monkeypatch, ring: dict[str, list[str]], policy_principals: dict, forbidden=None):
    monkeypatch.setattr(ex, "RING", ring)
    monkeypatch.setattr(ex, "FORBIDDEN", forbidden)
    policy = approvals_policy.Policy(
        approver="owner", cosign_effects=frozenset(), principals=policy_principals,
    )
    monkeypatch.setattr(approvals_policy, "load_policy", lambda path=None: policy)
    principals = {
        "owner": {"kind": "human"},
        "cos": {"kind": "agent", "role": "chief of staff"},
        "ops": {"kind": "agent"},
        "qa": {"kind": "agent"},
    }
    monkeypatch.setattr(
        actor_identity, "principal_of",
        lambda name: (name, principals[name]) if name in principals else (None, None),
    )
    monkeypatch.setattr(roster, "by_role", lambda role, path=None: "cos" if role == "chief of staff" else None)


def test_ring_and_forbidden_come_from_roster(monkeypatch):
    monkeypatch.setattr(
        roster, "section",
        lambda key, path=None: {"ring": {"cos": ["ops"]}, "forbidden": ["ops", "boss"]}
        if key == "delegation_exercise" else {},
    )
    assert ex._exercise() == ({"cos": ["ops"]}, ("ops", "boss"))


def test_fresh_install_seeds_nothing(monkeypatch, tmp_path, capsys):
    _patch_env(monkeypatch, {}, {})
    assert ex.main(["seed", "--space", str(tmp_path), "--as", "anyone", "--day", "2026-12-20"]) == 0
    assert "delegates to nobody" in capsys.readouterr().out


def test_today_resolves_to_utc_date(monkeypatch):
    seen = {}
    monkeypatch.setattr(ex, "cmd_status", lambda a: seen.setdefault("day", a.day) and 0)
    ex.main(["status", "--space", "/nonexistent", "--day", "today"])
    assert seen["day"] == datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def test_seed_is_idempotent_enforces_policy_and_commits_inputs(monkeypatch, tmp_path):
    space = _init_space(tmp_path)
    ring = {"cos": ["ops", "qa"], "ops": ["qa"]}
    principals = {"cos": {"may_delegate_to": ["ops", "qa"]}, "ops": {"may_delegate_to": ["qa"]}}
    _patch_env(monkeypatch, ring, principals, forbidden=("ops", "cos"))
    day = "2026-12-20"

    assert ex.main(["seed", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    assert ex.main(["seed", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    assert ex.main(["seeded", "--space", str(space), "--from", "cos", "--day", day]) == 0
    assert ex.main(["seeded", "--space", str(space), "--from", "ops", "--day", day]) == 1

    # Assert refusal on forbidden edge passes when policy forbids ops -> cos
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture",
                    "--day", day, "--assert-refusals"]) == 0
    tasks = ex._drill_tasks(space, day)
    assert len(tasks) == 3
    for t in tasks.values():
        assert t["drill"] == ex.MARK
        assert t["state"] == "NEXT"
        assert t["check"]
    # Input file is committed to git HEAD
    src, _ = ex._paths("cos", "ops", day)
    assert subprocess.run(["git", "-C", str(space), "cat-file", "-e", f"HEAD:{src}"]).returncode == 0


def test_seed_refuses_disallowed_pair(monkeypatch, tmp_path):
    space = _init_space(tmp_path)
    _patch_env(monkeypatch, {"ops": ["cos"]}, {"ops": {"may_delegate_to": []}})
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture", "--day", "2026-12-20"]) == 1
    assert not ex._drill_tasks(space, "2026-12-20")


def test_approve_status_and_sweep(monkeypatch, tmp_path):
    space = _init_space(tmp_path)
    ring = {"cos": ["ops"], "ops": ["qa"]}
    principals = {"cos": {"may_delegate_to": ["ops"]}, "ops": {"may_delegate_to": ["qa"]}}
    _patch_env(monkeypatch, ring, principals)
    day = "2026-12-20"

    assert ex.main(["seed", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture", "--day", day]) == 0

    # Independent approvals: cos approves ops->qa; owner approves cos->ops
    assert ex.main(["approve", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    assert ex.main(["approve", "--space", str(space), "--as", "owner", "--writer", "owner@fixture", "--day", day]) == 0

    tasks = ex._drill_tasks(space, day)
    by_key = {t["key"]: t for t in tasks.values()}
    assert "cos" in (by_key[ex._key("ops", "qa", day)].get("approved_by") or "")
    assert ex.main(["status", "--space", str(space), "--day", day]) == 1

    # Simulate verified completion for ops->qa only
    t_qa = by_key[ex._key("ops", "qa", day)]
    L.Ledger(space, "qa@fixture").claim(t_qa["id"])
    L.Ledger(space, "qa@fixture").set(t_qa["id"], state="REVIEW")
    L.Log(space, "qa@fixture").write("run", data={"tasks": [{
        "task": t_qa["id"], "outcome": "review", "check": t_qa["check"], "artifact_commit": "a" * 40,
    }]})
    assert ex.main(["status", "--space", str(space), "--day", day]) == 1

    # Sweep cancels only the still-open cos->ops task, leaves REVIEW untouched
    assert ex.main(["sweep", "--space", str(space), "--as", "owner", "--writer", "owner@fixture", "--day", day]) == 0
    after = {t["key"]: t for t in ex._drill_tasks(space, day).values()}
    assert after[ex._key("cos", "ops", day)]["state"] == "CANCELLED"
    assert after[ex._key("ops", "qa", day)]["state"] == "REVIEW"
