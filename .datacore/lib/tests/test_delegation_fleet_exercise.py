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


def _patch_env(monkeypatch, ring: dict[str, list[str]], policy_principals: dict | None, forbidden=None):
    monkeypatch.setattr(ex, "RING", ring)
    monkeypatch.setattr(ex, "FORBIDDEN", forbidden)
    policy = approvals_policy.Policy(
        approver="owner", cosign_effects=frozenset(), principals=policy_principals,
    )
    monkeypatch.setattr(approvals_policy, "load_policy", lambda path=None: policy)
    principals = {
        "owner": {"kind": "human"},
        "cos": {"kind": "agent", "role": "chief of staff"},
        "ops": {"kind": "agent", "writes_as": ["opsbot"]},
        "qa": {"kind": "agent"},
    }

    def _principal_of(name):
        if name in principals:
            return name, principals[name]
        for pname, entry in principals.items():
            if name in (entry.get("writes_as") or []):
                return pname, entry
        return None, None

    monkeypatch.setattr(actor_identity, "principal_of", _principal_of)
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


def test_today_resolves_to_utc_date_and_rejects_bad_day(monkeypatch):
    seen = {}
    monkeypatch.setattr(ex, "cmd_status", lambda a: seen.setdefault("day", a.day) and 0)
    ex.main(["status", "--space", "/nonexistent", "--day", "today"])
    assert seen["day"] == datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    assert ex.main(["status", "--space", "/nonexistent", "--day", "2026-12-20;rm -rf /"]) == 2
    assert ex.main(["status", "--space", "/nonexistent", "--day", "../etc"]) == 2


def test_seed_is_idempotent_pure_ledger_and_enforces_policy(monkeypatch, tmp_path):
    space = _init_space(tmp_path)
    ring = {"cos": ["ops", "qa"], "ops": ["qa"]}
    principals = {"cos": {"may_delegate_to": ["ops", "qa"]}, "ops": {"may_delegate_to": ["qa"]}}
    _patch_env(monkeypatch, ring, principals, forbidden=("ops", "cos"))
    day = "2026-12-20"
    head_before = subprocess.check_output(["git", "-C", str(space), "rev-parse", "HEAD"], text=True).strip()

    assert ex.main(["seed", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    assert ex.main(["seed", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    assert ex.main(["seeded", "--space", str(space), "--from", "cos", "--day", day]) == 0
    assert ex.main(["seeded", "--space", str(space), "--from", "ops", "--day", day]) == 1
    assert ex.main(["seeded", "--space", str(space), "--day", day]) == 1

    # Assert refusal on forbidden edge passes when policy forbids ops -> cos
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture",
                    "--day", day, "--assert-refusals"]) == 0
    tasks = ex._drill_tasks(space, day)
    assert len(tasks) == 3
    for t in tasks.values():
        assert t["drill"] == ex.MARK
        assert t["state"] == "NEXT"
        assert t["check"]
    # Pure ledger seeding: no extra non-ledger commits on HEAD
    head_after = subprocess.check_output(["git", "-C", str(space), "rev-parse", "HEAD"], text=True).strip()
    assert head_after == head_before


def test_policy_fails_closed_for_missing_unknown_or_self_delegation(monkeypatch, tmp_path):
    space = _init_space(tmp_path)
    _patch_env(monkeypatch, {"ops": ["cos"]}, None)
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture", "--day", "2026-12-20"]) == 1
    _patch_env(monkeypatch, {"ops": ["cos"]}, {"cos": {"may_delegate_to": ["ops"]}})
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture", "--day", "2026-12-20"]) == 1
    _patch_env(monkeypatch, {"ops": ["ops"]}, {"ops": {"may_delegate_to": ["ops"]}})
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture", "--day", "2026-12-20"]) == 1
    assert not ex._drill_tasks(space, "2026-12-20")


def test_writer_must_match_actor_on_seed_and_approve(monkeypatch, tmp_path):
    space = _init_space(tmp_path)
    ring = {"ops": ["qa"]}
    principals = {"ops": {"may_delegate_to": ["qa"]}}
    _patch_env(monkeypatch, ring, principals)
    day = "2026-12-20"
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "qa@fixture", "--day", day]) == 1
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture", "--day", day]) == 0
    assert ex.main(["approve", "--space", str(space), "--as", "cos", "--writer", "qa@fixture", "--day", day]) == 1
    assert ex.main(["approve", "--space", str(space), "--as", "qa", "--writer", "qa@fixture", "--day", day]) == 1


def test_approve_status_requires_full_ring_and_sweep(monkeypatch, tmp_path):
    space = _init_space(tmp_path)
    ring = {"cos": ["ops"], "ops": ["qa"]}
    principals = {"cos": {"may_delegate_to": ["ops"]}, "ops": {"may_delegate_to": ["qa"]}}
    _patch_env(monkeypatch, ring, principals)
    day = "2026-12-20"

    # Seed only ops->qa; verify status fails when cos->ops is unseeded even after ops->qa is verified
    assert ex.main(["seed", "--space", str(space), "--as", "ops", "--writer", "ops@fixture", "--day", day]) == 0
    assert ex.main(["approve", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    t_qa = next(iter(ex._drill_tasks(space, day).values()))
    assert "cos" in (t_qa.get("approved_by") or "")
    L.Ledger(space, "qa@fixture").claim(t_qa["id"])
    L.Ledger(space, "qa@fixture").set(t_qa["id"], state="REVIEW")
    L.Log(space, "qa@fixture").write("run", data={"tasks": [{
        "task": t_qa["id"], "outcome": "review", "check": t_qa["check"], "artifact_commit": "a" * 40,
    }]})
    assert ex.main(["status", "--space", str(space), "--day", day]) == 1

    # Seed cos->ops and approve as owner, then sweep cancels only open task
    assert ex.main(["seed", "--space", str(space), "--as", "cos", "--writer", "cos@fixture", "--day", day]) == 0
    assert ex.main(["approve", "--space", str(space), "--as", "owner", "--writer", "owner@fixture", "--day", day]) == 0
    assert ex.main(["status", "--space", str(space), "--day", day]) == 1

    assert ex.main(["sweep", "--space", str(space), "--as", "owner", "--writer", "owner@fixture", "--day", day]) == 0
    after = {t["key"]: t for t in ex._drill_tasks(space, day).values()}
    assert after[ex._key("cos", "ops", day)]["state"] == "CANCELLED"
    assert after[ex._key("ops", "qa", day)]["state"] == "REVIEW"
