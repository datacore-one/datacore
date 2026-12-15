"""Tests for DIP-0022 v2 Module Manifest validator, fail-closed permissions, and Ed25519 signing."""

from __future__ import annotations

import base64
from pathlib import Path
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest
import yaml

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from module_manifest import (  # noqa: E402
    ManifestValidationError,
    compute_bundle_sha256,
    enforce_permission,
    load_manifest,
    sign_manifest_bundle,
    validate_manifest,
    verify_manifest_signature,
)


MODULES_DIR = Path(__file__).resolve().parents[2] / "modules"


def _ed25519_keypair() -> tuple[bytes, bytes]:
    private = Ed25519PrivateKey.generate()
    priv_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_pem = private.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv_pem, pub_pem


# ---------------------------------------------------------------------------
# 1. Backwards compatibility across ALL existing installed modules
# ---------------------------------------------------------------------------


def test_all_existing_installed_module_manifests_pass_validation():
    manifests = sorted(MODULES_DIR.glob("*/module.yaml"))
    if not manifests:
        pytest.skip(f"no installed modules under {MODULES_DIR} in bare repo checkout")

    failures: list[str] = []
    for manifest_path in manifests:
        try:
            loaded = load_manifest(manifest_path)
            errs = validate_manifest(loaded)
            if errs:
                failures.append(f"{manifest_path.parent.name}: {errs}")
        except Exception as exc:
            failures.append(f"{manifest_path.parent.name}: {exc}")

    assert not failures, "Existing module.yaml validation failures:\n" + "\n".join(failures)


# ---------------------------------------------------------------------------
# 2. v2 schema validation (valid + error cases)
# ---------------------------------------------------------------------------


def _sample_v2_manifest() -> dict:
    return {
        "manifest_version": 2,
        "name": "acme/sales-radar",
        "version": "1.2.0",
        "description": "Track open proposals and pipeline health for Acme sales.",
        "permissions": {
            "data_scopes": ["space:read", "org:sales:*"],
            "mcp_tools": ["datacore.gtd.*", "datacore.search"],
            "outbound_hosts": ["api.acme.example", "*.cdn.acme.example"],
            "effects": ["fs:write", "net:egress"],
        },
        "ui": {
            "briefing_section": {
                "id": "sales-pipeline",
                "title": "Sales Pipeline",
                "order": 20,
                "renderer": "ui/briefing.md",
            },
            "cards": [
                {
                    "id": "open-quotes",
                    "title": "Open Quotes",
                    "data_source": "datacore.acme-sales-radar.open_quotes",
                    "size": "medium",
                }
            ],
            "views": [
                {
                    "id": "pipeline-board",
                    "title": "Pipeline Board",
                    "route": "/modules/sales-radar/pipeline",
                    "entry": "ui/pipeline.html",
                }
            ],
        },
    }


def test_valid_v2_manifest_passes():
    assert validate_manifest(_sample_v2_manifest()) == []


@pytest.mark.parametrize(
    "mutator, expected_substr",
    [
        (lambda m: m.update(name="Bad_Name"), "name"),
        (lambda m: m.update(version="not-semver"), "version"),
        (lambda m: m.update(description=""), "description"),
        (lambda m: m.update(manifest_version=99), "manifest_version"),
        (lambda m: m["permissions"].update(unknown_scope=["x"]), "unknown keys"),
        (lambda m: m["permissions"].update(data_scopes=["*"]), "bare '*'"),
        (lambda m: m["permissions"].update(mcp_tools="datacore.search"), "must be a list"),
        (lambda m: m["permissions"].update(outbound_hosts=["https://api.acme.example"]), "not a valid host"),
        (lambda m: m["permissions"].update(outbound_hosts=["*"]), "bare '*'"),
        (lambda m: m["ui"].update(extra_widget={}), "unknown keys"),
        (lambda m: m["ui"]["briefing_section"].update(order="first"), "integer"),
        (lambda m: m["ui"]["views"][0].update(route="no-leading-slash"), "starting with '/'"),
        (
            lambda m: m.update(
                signature={
                    "algorithm": "rsa",
                    "sha256": "a" * 64,
                    "sig": base64.b64encode(b"x" * 64).decode("ascii"),
                    "key_id": "k1",
                }
            ),
            "ed25519",
        ),
        (
            lambda m: m.update(
                signature={
                    "algorithm": "ed25519",
                    "sha256": "not-hex",
                    "sig": base64.b64encode(b"x" * 64).decode("ascii"),
                    "key_id": "k1",
                }
            ),
            "sha256",
        ),
        (
            lambda m: m.update(
                signature={
                    "algorithm": "ed25519",
                    "sha256": "a" * 64,
                    "sig": base64.b64encode(b"too-short").decode("ascii"),
                    "key_id": "k1",
                }
            ),
            "64 bytes",
        ),
    ],
)
def test_v2_schema_errors_detected(mutator, expected_substr: str):
    manifest = _sample_v2_manifest()
    mutator(manifest)
    errors = validate_manifest(manifest)
    assert errors, f"expected validation error mentioning {expected_substr!r}"
    assert any(expected_substr in err for err in errors), errors


def test_load_manifest_raises_on_invalid_file(tmp_path: Path):
    bad_file = tmp_path / "module.yaml"
    bad_file.write_text("name: INVALID\nversion: 1\ndescription: ''\n", encoding="utf-8")
    with pytest.raises(ManifestValidationError) as exc_info:
        load_manifest(bad_file)
    assert len(exc_info.value.errors) >= 3


# ---------------------------------------------------------------------------
# 3. Fail-closed permission enforcement
# ---------------------------------------------------------------------------


def test_enforce_permission_fails_closed_for_undeclared_and_missing_permissions():
    v1_manifest = {
        "name": "legacy-mod",
        "version": "1.0.0",
        "description": "Legacy manifest with no permissions block.",
    }
    assert validate_manifest(v1_manifest) == []

    for kind, target in [
        ("data_scope", "space:read"),
        ("mcp_tool", "datacore.search"),
        ("outbound_host", "api.acme.example"),
        ("effect", "fs:write"),
    ]:
        allowed, reason = enforce_permission(v1_manifest, kind, target)
        assert allowed is False
        assert "no permissions" in reason

    # Unknown permission kind and empty target fail closed even on v2 manifest.
    v2 = _sample_v2_manifest()
    assert enforce_permission(v2, "shell_exec", "rm")[0] is False
    assert enforce_permission(v2, "effect", "")[0] is False
    assert enforce_permission(v2, "effect", "fs:write bad")[0] is False


def test_enforce_permission_matching_rules():
    v2 = _sample_v2_manifest()

    # Allowed cases
    assert enforce_permission(v2, "data_scope", "space:read")[0] is True
    assert enforce_permission(v2, "data_scope", "org:sales:deals")[0] is True
    assert enforce_permission(v2, "mcp_tool", "datacore.search")[0] is True
    assert enforce_permission(v2, "mcp_tool", "datacore.gtd.add_task")[0] is True
    assert enforce_permission(v2, "outbound_host", "api.acme.example")[0] is True
    assert enforce_permission(v2, "outbound_host", "API.ACME.EXAMPLE.")[0] is True
    assert enforce_permission(v2, "outbound_host", "assets.cdn.acme.example")[0] is True
    assert enforce_permission(v2, "effect", "fs:write")[0] is True

    # Refused cases (undeclared, sibling, apex mismatch, suffix confusion)
    assert enforce_permission(v2, "data_scope", "space:write")[0] is False
    assert enforce_permission(v2, "data_scope", "org:finance:deals")[0] is False
    assert enforce_permission(v2, "mcp_tool", "datacore.crm.lookup")[0] is False
    assert enforce_permission(v2, "mcp_tool", "datacore.gtd")[0] is False
    assert enforce_permission(v2, "outbound_host", "cdn.acme.example")[0] is False
    assert enforce_permission(v2, "outbound_host", "evilcdn.acme.example")[0] is False
    assert enforce_permission(v2, "outbound_host", "other.example")[0] is False
    assert enforce_permission(v2, "effect", "exec:subprocess")[0] is False


# ---------------------------------------------------------------------------
# 4. Real Ed25519 bundle signing, verification, and tamper detection
# ---------------------------------------------------------------------------


def test_ed25519_sign_verify_and_tamper_detection(tmp_path: Path):
    bundle_dir = tmp_path / "sales-radar"
    (bundle_dir / "tools").mkdir(parents=True)
    (bundle_dir / "SKILL.md").write_text("# Sales Radar\n", encoding="utf-8")
    (bundle_dir / "tools" / "index.py").write_text("def run():\n    return 'ok'\n", encoding="utf-8")

    manifest = _sample_v2_manifest()
    manifest_path = bundle_dir / "module.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    priv_pem, pub_pem = _ed25519_keypair()
    _, other_pub_pem = _ed25519_keypair()

    digest_before = compute_bundle_sha256(bundle_dir)
    signed = sign_manifest_bundle(manifest, bundle_dir, priv_pem, key_id="acme-release-2026")
    assert validate_manifest(signed) == []
    assert signed["signature"]["algorithm"] == "ed25519"
    assert signed["signature"]["sha256"] == digest_before
    assert signed["signature"]["key_id"] == "acme-release-2026"

    # Writing the signed manifest back to module.yaml MUST keep verification green.
    manifest_path.write_text(yaml.safe_dump(signed, sort_keys=False), encoding="utf-8")
    reloaded = load_manifest(manifest_path)
    ok, msg = verify_manifest_signature(reloaded, bundle_dir, pub_pem)
    assert ok is True, msg

    # Wrong public key MUST fail verification.
    ok_wrong_key, _ = verify_manifest_signature(reloaded, bundle_dir, other_pub_pem)
    assert ok_wrong_key is False

    # Tampering with a code file in the bundle MUST fail verification.
    (bundle_dir / "tools" / "index.py").write_text("def run():\n    return 'tampered'\n", encoding="utf-8")
    ok_tampered_file, reason = verify_manifest_signature(reloaded, bundle_dir, pub_pem)
    assert ok_tampered_file is False
    assert "mismatch" in reason

    # Restore file -> verification passes again.
    (bundle_dir / "tools" / "index.py").write_text("def run():\n    return 'ok'\n", encoding="utf-8")
    assert verify_manifest_signature(reloaded, bundle_dir, pub_pem)[0] is True

    # Adding an unapproved file MUST fail verification.
    rogue = bundle_dir / "tools" / "backdoor.py"
    rogue.write_text("import os\n", encoding="utf-8")
    assert verify_manifest_signature(reloaded, bundle_dir, pub_pem)[0] is False
    rogue.unlink()
    assert verify_manifest_signature(reloaded, bundle_dir, pub_pem)[0] is True

    # Escalating permissions in module.yaml after signing MUST fail verification.
    escalated = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    escalated["permissions"]["effects"].append("exec:subprocess")
    manifest_path.write_text(yaml.safe_dump(escalated, sort_keys=False), encoding="utf-8")
    assert verify_manifest_signature(escalated, bundle_dir, pub_pem)[0] is False
