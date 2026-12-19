"""Tests for unified role.yaml and module.yaml operating_mode / authority_policy schemas."""
from __future__ import annotations

from pathlib import Path

import pytest

from module_manifest import validate_manifest
from role_manifest import (
    OPERATING_MODES,
    RoleManifestError,
    load_role_manifest,
    validate_authority_policy,
    validate_operating_mode,
    validate_role_manifest,
)

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "templates" / "roles"


def test_operating_modes_enum_and_validation() -> None:
    assert OPERATING_MODES == frozenset({"resident", "periodic", "on-demand"})
    for mode in ("resident", "periodic", "on-demand"):
        errs: list[str] = []
        validate_operating_mode(mode, errs)
        assert errs == []
    errs = []
    validate_operating_mode("daemon", errs)
    assert len(errs) == 1


def test_authority_policy_validation_rules() -> None:
    valid = {
        "can_spend": True,
        "max_spend_usd": 25.0,
        "can_communicate_externally": False,
        "can_merge": False,
        "can_deploy": False,
        "approval_required": ["external.send", "deploy"],
        "allowed_effects": ["task.update"],
        "denied_effects": ["git.push.force"],
        "escalates_to": "principal",
    }
    errs: list[str] = []
    validate_authority_policy(valid, errs)
    assert errs == []

    # Fail-closed on unknown key
    errs = []
    validate_authority_policy({"can_fly": True}, errs)
    assert any("unknown keys" in e for e in errs)

    # Contradictory spend bounds
    errs = []
    validate_authority_policy({"can_spend": False, "max_spend_usd": 10}, errs)
    assert any("cannot be positive" in e for e in errs)

    # Rejects bare wildcard or bool spend
    errs = []
    validate_authority_policy({"allowed_effects": ["*"], "max_spend_usd": True}, errs)
    assert len(errs) == 2


def test_load_role_yaml_and_markdown_templates(tmp_path: Path) -> None:
    role_yaml = tmp_path / "role.yaml"
    role_yaml.write_text(
        "role: dev.backend\n"
        "title: Backend Engineer\n"
        "operating_mode: on-demand\n"
        "authority_policy:\n"
        "  can_spend: false\n"
        "  can_merge: false\n"
        "  escalates_to: cto\n",
        encoding="utf-8",
    )
    loaded = load_role_manifest(role_yaml)
    assert loaded["operating_mode"] == "on-demand"
    assert loaded["authority_policy"]["escalates_to"] == "cto"

    cos = load_role_manifest(TEMPLATES_DIR / "chief-of-staff.base.md")
    assert cos["role"] == "chief-of-staff"
    assert cos["operating_mode"] == "resident"
    assert cos["authority_policy"]["can_spend"] is False

    bad = tmp_path / "bad.yaml"
    bad.write_text("role: BAD_ID\ntitle: X\noperating_mode: invalid\n", encoding="utf-8")
    with pytest.raises(RoleManifestError):
        load_role_manifest(bad)


def test_module_manifest_validates_operating_mode_and_authority_policy() -> None:
    base = {
        "manifest_version": 2,
        "name": "example-mod",
        "version": "1.0.0",
        "description": "Example module",
    }
    assert validate_manifest(base) == []

    with_valid = {
        **base,
        "operating_mode": "periodic",
        "authority_policy": {"can_spend": False, "can_deploy": False, "escalates_to": "owner"},
    }
    assert validate_manifest(with_valid) == []

    with_bad = {
        **base,
        "operating_mode": "forever",
        "authority_policy": {"unknown_key": 1},
    }
    errs = validate_manifest(with_bad)
    assert any("operating_mode" in e for e in errs)
    assert any("unknown keys" in e for e in errs)


def test_validate_role_manifest_rejects_non_mapping() -> None:
    assert validate_role_manifest(["not", "a", "dict"])
