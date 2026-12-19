"""Tests for unified role.yaml and module.yaml operating_mode / authority_policy schemas."""
from __future__ import annotations

import math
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

    # Fail-closed on unknown string and non-string YAML 1.1 keys (bool/int)
    errs = []
    validate_authority_policy({"can_fly": True, True: False, 123: 1}, errs)
    assert any("unknown keys" in e for e in errs)

    # Spend bounds fail-closed: positive max_spend_usd requires explicit can_spend: true
    for bad_policy in (
        {"can_spend": False, "max_spend_usd": 10},
        {"max_spend_usd": 10},
        {"can_spend": None, "max_spend_usd": 10},
        {"can_spend": True, "max_spend_usd": -1},
        {"can_spend": True, "max_spend_usd": math.nan},
        {"can_spend": True, "max_spend_usd": math.inf},
    ):
        errs = []
        validate_authority_policy(bad_policy, errs)
        assert errs, f"expected error for {bad_policy}"

    # Rejects bare wildcard, bool spend, and whitespace in escalates_to
    errs = []
    validate_authority_policy(
        {"allowed_effects": ["*"], "max_spend_usd": True, "escalates_to": "owner with space"}, errs
    )
    assert len(errs) == 3


def test_frontmatter_security_and_all_templates(tmp_path: Path) -> None:
    # Trailing newline in role ID must be rejected
    assert validate_role_manifest({"role": "chief-of-staff\n", "title": "CoS"})

    # Multiline scalar containing ---- must NOT truncate frontmatter and bypass authority_policy
    tricky = tmp_path / "tricky.md"
    tricky.write_text(
        "---\nrole: dev\ntitle: |\n  hello\n----\nauthority_policy:\n  can_spend: not-a-bool\n---\nBody\n",
        encoding="utf-8",
    )
    with pytest.raises(RoleManifestError):
        load_role_manifest(tricky)

    # CRLF + UTF-8 BOM + leading auto-generated comment all parse cleanly
    crlf = tmp_path / "crlf.md"
    crlf.write_bytes(
        "\ufeff<!-- AUTO-GENERATED -->\r\n---\r\nrole: dev.backend\r\ntitle: Backend\r\n"
        "operating_mode: on-demand\r\nauthority_policy:\r\n  can_spend: false\r\n---\r\nBody\r\n".encode("utf-8")
    )
    parsed = load_role_manifest(crlf)
    assert parsed["operating_mode"] == "on-demand"
    assert parsed["authority_policy"]["can_spend"] is False

    # YAML 1.1 non-string keys in role.yaml raise RoleManifestError (not TypeError)
    bad_keys = tmp_path / "bad_keys.yaml"
    bad_keys.write_text("role: dev\ntitle: Dev\nauthority_policy:\n  on: true\n  123: foo\n", encoding="utf-8")
    with pytest.raises(RoleManifestError):
        load_role_manifest(bad_keys)

    # Every tracked role template in .datacore/templates/roles/ loads cleanly
    templates = sorted(TEMPLATES_DIR.glob("*.base.md"))
    assert templates
    for tpl in templates:
        loaded = load_role_manifest(tpl)
        assert loaded["role"]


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
