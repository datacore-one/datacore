"""DIP-0022 v2 Module Manifest validator, fail-closed permission guard, and Ed25519 signer.

Validates both v1 and v2 ``module.yaml`` manifests (keeping 100% backwards
compatibility with existing modules in ``.datacore/modules/*/module.yaml``),
enforces fail-closed v2 ``permissions`` declarations, and computes/signs/verifies
deterministic SHA-256 + Ed25519 signatures over module bundles.
"""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import hmac
import json
from pathlib import Path
import re
from typing import Any

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    load_pem_private_key,
    load_pem_public_key,
)


class ManifestValidationError(ValueError):
    """Raised when a module manifest fails YAML parsing or DIP-0022 validation."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors or [message])


NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)?$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

PERMISSION_KIND_MAP: dict[str, str] = {
    "data_scope": "data_scopes",
    "mcp_tool": "mcp_tools",
    "outbound_host": "outbound_hosts",
    "effect": "effects",
}

VALID_PERMISSION_KINDS: frozenset[str] = frozenset(PERMISSION_KIND_MAP.keys())
VALID_PERMISSION_KEYS: frozenset[str] = frozenset(PERMISSION_KIND_MAP.values())
VALID_UI_KEYS: frozenset[str] = frozenset({"briefing_section", "cards", "views"})
VALID_SIGNATURE_KEYS: frozenset[str] = frozenset({"algorithm", "sha256", "sig", "key_id", "signed_at"})

BUNDLE_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
})
BUNDLE_SKIP_FILES: frozenset[str] = frozenset({
    ".DS_Store",
    "CLAUDE.local.md",
    "CLAUDE.md",
})

SIGNING_DOMAIN_SEPARATOR = b"datacore-module-manifest-v2\n"


def _is_valid_host_pattern(pattern: str) -> bool:
    if not pattern or any(ch.isspace() for ch in pattern):
        return False
    if "://" in pattern or "/" in pattern or ":" in pattern:
        return False
    host = pattern.lower().rstrip(".")
    if host == "*":
        return False
    if host.startswith("*."):
        host = host[2:]
        if not host or "." not in host:
            return False
    if "*" in host:
        return False
    labels = host.split(".")
    return all(bool(HOST_LABEL_RE.match(label)) for label in labels)


def _validate_string_list(
    value: Any,
    field_path: str,
    errors: list[str],
    *,
    disallow_whitespace: bool = True,
    disallow_bare_wildcard: bool = True,
) -> list[str]:
    if not isinstance(value, list):
        errors.append(f"{field_path} must be a list of non-empty strings")
        return []
    out: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{field_path}[{idx}] must be a non-empty string")
            continue
        if disallow_whitespace and any(ch.isspace() for ch in item):
            errors.append(f"{field_path}[{idx}] must not contain whitespace: {item!r}")
            continue
        if disallow_bare_wildcard and item.strip() == "*":
            errors.append(f"{field_path}[{idx}] must not use bare '*' wildcard")
            continue
        out.append(item)
    return out


def _validate_permissions(perms: Any, errors: list[str]) -> None:
    if not isinstance(perms, dict):
        errors.append("permissions must be a mapping")
        return
    unknown = sorted(set(perms.keys()) - VALID_PERMISSION_KEYS)
    if unknown:
        errors.append(f"permissions contains unknown keys: {', '.join(unknown)}")
    for key in ("data_scopes", "mcp_tools", "effects"):
        if key in perms and perms[key] is not None:
            _validate_string_list(perms[key], f"permissions.{key}", errors)
    if "outbound_hosts" in perms and perms["outbound_hosts"] is not None:
        hosts = _validate_string_list(perms["outbound_hosts"], "permissions.outbound_hosts", errors)
        for idx, host in enumerate(hosts):
            if not _is_valid_host_pattern(host):
                errors.append(f"permissions.outbound_hosts[{idx}] is not a valid host pattern: {host!r}")


def _validate_ui(ui: Any, errors: list[str]) -> None:
    if not isinstance(ui, dict):
        errors.append("ui must be a mapping")
        return
    unknown = sorted(set(ui.keys()) - VALID_UI_KEYS)
    if unknown:
        errors.append(f"ui contains unknown keys: {', '.join(unknown)}")

    if "briefing_section" in ui and ui["briefing_section"] is not None:
        bs = ui["briefing_section"]
        if not isinstance(bs, dict):
            errors.append("ui.briefing_section must be a mapping")
        else:
            for req in ("id", "title"):
                if not isinstance(bs.get(req), str) or not bs[req].strip():
                    errors.append(f"ui.briefing_section.{req} must be a non-empty string")
            if "order" in bs and bs["order"] is not None:
                if isinstance(bs["order"], bool) or not isinstance(bs["order"], int):
                    errors.append("ui.briefing_section.order must be an integer")
            for opt in ("renderer", "template", "component"):
                if opt in bs and bs[opt] is not None and not isinstance(bs[opt], str):
                    errors.append(f"ui.briefing_section.{opt} must be a string")

    if "cards" in ui and ui["cards"] is not None:
        cards = ui["cards"]
        if not isinstance(cards, list):
            errors.append("ui.cards must be a list of mappings")
        else:
            for idx, card in enumerate(cards):
                if not isinstance(card, dict):
                    errors.append(f"ui.cards[{idx}] must be a mapping")
                    continue
                for req in ("id", "title"):
                    if not isinstance(card.get(req), str) or not card[req].strip():
                        errors.append(f"ui.cards[{idx}].{req} must be a non-empty string")
                for opt in ("data_source", "component", "size"):
                    if opt in card and card[opt] is not None and not isinstance(card[opt], str):
                        errors.append(f"ui.cards[{idx}].{opt} must be a string")

    if "views" in ui and ui["views"] is not None:
        views = ui["views"]
        if not isinstance(views, list):
            errors.append("ui.views must be a list of mappings")
        else:
            for idx, view in enumerate(views):
                if not isinstance(view, dict):
                    errors.append(f"ui.views[{idx}] must be a mapping")
                    continue
                for req in ("id", "title"):
                    if not isinstance(view.get(req), str) or not view[req].strip():
                        errors.append(f"ui.views[{idx}].{req} must be a non-empty string")
                route = view.get("route")
                if not isinstance(route, str) or not route.startswith("/"):
                    errors.append(f"ui.views[{idx}].route must be a string starting with '/'")
                for opt in ("entry", "component"):
                    if opt in view and view[opt] is not None and not isinstance(view[opt], str):
                        errors.append(f"ui.views[{idx}].{opt} must be a string")


def _validate_signature(sig: Any, errors: list[str]) -> None:
    if not isinstance(sig, dict):
        errors.append("signature must be a mapping")
        return
    unknown = sorted(set(sig.keys()) - VALID_SIGNATURE_KEYS)
    if unknown:
        errors.append(f"signature contains unknown keys: {', '.join(unknown)}")
    algorithm = sig.get("algorithm")
    if algorithm != "ed25519":
        errors.append(f"signature.algorithm must be 'ed25519', got {algorithm!r}")
    sha256_val = sig.get("sha256")
    if not isinstance(sha256_val, str) or not SHA256_HEX_RE.match(sha256_val):
        errors.append("signature.sha256 must be a 64-character lowercase hex digest")
    sig_val = sig.get("sig")
    if not isinstance(sig_val, str) or not sig_val.strip():
        errors.append("signature.sig must be a non-empty base64 string")
    else:
        try:
            decoded = base64.b64decode(sig_val.encode("ascii"), validate=True)
            if len(decoded) != 64:
                errors.append("signature.sig must decode to 64 bytes for ed25519")
        except Exception:
            errors.append("signature.sig must be valid base64")
    key_id = sig.get("key_id")
    if not isinstance(key_id, str) or not key_id.strip():
        errors.append("signature.key_id must be a non-empty string")
    if "signed_at" in sig and sig["signed_at"] is not None and not isinstance(sig["signed_at"], str):
        errors.append("signature.signed_at must be a string")


def _validate_v2_extensions(data: dict[str, Any], errors: list[str]) -> None:
    from role_manifest import validate_authority_policy, validate_operating_mode

    validators = (
        ("permissions", _validate_permissions),
        ("ui", _validate_ui),
        ("signature", _validate_signature),
        ("operating_mode", validate_operating_mode),
        ("authority_policy", validate_authority_policy),
    )
    for key, validator in validators:
        val = data.get(key)
        if val is not None:
            validator(val, errors)


def validate_manifest(data: Any) -> list[str]:
    """Validate a parsed module manifest dict against DIP-0022 v1 and v2 rules.

    Returns a list of human-readable error strings; an empty list means valid.
    Existing v1/v2 manifests without ``permissions``, ``ui``, or ``signature``
    validate cleanly for full backwards compatibility.
    """
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["manifest root must be a mapping"]

    # Core required fields
    name = data.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        errors.append(f"name must be a valid lowercase module identifier, got {name!r}")

    version = data.get("version")
    if not isinstance(version, str) or not VERSION_RE.match(version):
        errors.append(f"version must be a semantic version string (e.g. '1.0.0'), got {version!r}")

    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append("description must be a non-empty string")

    if "manifest_version" in data and data["manifest_version"] is not None:
        mv = data["manifest_version"]
        if isinstance(mv, bool) or not isinstance(mv, int) or mv not in (1, 2):
            errors.append(f"manifest_version must be 1 or 2, got {mv!r}")

    if "builtin" in data and data["builtin"] is not None and not isinstance(data["builtin"], bool):
        errors.append("builtin must be a boolean")

    if "provides" in data and data["provides"] is not None and not isinstance(data["provides"], dict):
        errors.append("provides must be a mapping")

    if "context" in data and data["context"] is not None and not isinstance(data["context"], dict):
        errors.append("context must be a mapping")

    _validate_v2_extensions(data, errors)
    return errors


def load_manifest(path: Path | str, *, validate: bool = True) -> dict[str, Any]:
    """Load a ``module.yaml`` file (or module directory containing one)."""
    p = Path(path)
    if p.is_dir():
        p = p / "module.yaml"
    if not p.is_file():
        raise ManifestValidationError(f"module manifest not found: {p}")
    try:
        raw = p.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ManifestValidationError(f"failed to parse module manifest {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestValidationError(f"module manifest {p} must be a YAML mapping")
    if validate:
        errors = validate_manifest(data)
        if errors:
            raise ManifestValidationError(
                f"invalid module manifest {p}: {'; '.join(errors)}",
                errors=errors,
            )
    return data


def _match_host(pattern: str, target: str) -> bool:
    pat = pattern.lower().rstrip(".")
    tgt = target.lower().rstrip(".")
    if not pat or not tgt or pat == "*":
        return False
    if pat.startswith("*."):
        suffix = pat[1:]  # ".example.com"
        return tgt.endswith(suffix) and len(tgt) > len(suffix)
    return tgt == pat


def _match_dotted(pattern: str, target: str) -> bool:
    if not pattern or not target or pattern == "*":
        return False
    if pattern.endswith(".*"):
        prefix = pattern[:-1]  # keeps trailing dot
        return target.startswith(prefix) and len(target) > len(prefix)
    return target == pattern


def _match_colon_scoped(pattern: str, target: str) -> bool:
    if not pattern or not target or pattern == "*":
        return False
    if pattern.endswith(":*"):
        prefix = pattern[:-1]  # keeps trailing colon
        return target.startswith(prefix) and len(target) > len(prefix)
    return target == pattern


def enforce_permission(
    manifest: dict[str, Any],
    kind: str,
    target: str,
) -> tuple[bool, str]:
    """Fail-closed permission check against a manifest's ``permissions`` block.

    ``kind`` must be one of ``{"data_scope", "mcp_tool", "outbound_host", "effect"}``.
    Returns ``(allowed: bool, reason: str)``. Anything not explicitly declared
    in ``manifest["permissions"]`` is refused.
    """
    if kind not in VALID_PERMISSION_KINDS:
        return False, f"unknown permission kind: {kind!r}"
    if not isinstance(target, str) or not target.strip() or any(ch.isspace() for ch in target):
        return False, f"invalid permission target for {kind}: {target!r}"
    if not isinstance(manifest, dict):
        return False, "manifest is not a mapping"

    perms = manifest.get("permissions")
    if not isinstance(perms, dict):
        return False, f"manifest declares no permissions; {kind} {target!r} denied"

    section_key = PERMISSION_KIND_MAP[kind]
    declared = perms.get(section_key)
    if not isinstance(declared, list) or not declared:
        return False, f"{kind} {target!r} not declared in permissions.{section_key}"

    matcher = {
        "outbound_host": _match_host,
        "mcp_tool": _match_dotted,
        "data_scope": _match_colon_scoped,
        "effect": _match_colon_scoped,
    }[kind]

    for entry in declared:
        if isinstance(entry, str) and matcher(entry, target):
            return True, f"allowed by permissions.{section_key} entry {entry!r}"

    return False, f"{kind} {target!r} not granted by permissions.{section_key}"


def _canonical_manifest_bytes(path: Path) -> bytes:
    """Serialize ``module.yaml`` canonically without its ``signature`` block."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ManifestValidationError(f"module manifest {path} must be a YAML mapping")
    without_sig = {k: v for k, v in data.items() if k != "signature"}
    return json.dumps(
        without_sig,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")


def compute_bundle_sha256(directory: Path | str) -> str:
    """Compute a deterministic SHA-256 hex digest of a module bundle directory.

    Walks all non-excluded files in sorted POSIX relative-path order. For the
    top-level ``module.yaml``, hashes its canonical representation excluding the
    ``signature`` block so embedding a signature into ``module.yaml`` leaves the
    bundle hash stable while tampering with any manifest field or bundle file
    changes the digest.
    """
    root = Path(directory).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"module bundle directory does not exist: {directory}")

    rel_files: list[tuple[str, Path]] = []
    for current_dir, dirnames, filenames in _walk_sorted(root):
        dirnames[:] = sorted(d for d in dirnames if d not in BUNDLE_SKIP_DIRS)
        for fname in sorted(filenames):
            if fname in BUNDLE_SKIP_FILES or fname.endswith(".pyc"):
                continue
            fpath = current_dir / fname
            if fpath.is_symlink():
                resolved = fpath.resolve(strict=True)
                if not resolved.is_relative_to(root):
                    raise ValueError(f"module bundle symlink escapes directory: {fpath}")
            rel = fpath.relative_to(root).as_posix()
            rel_files.append((rel, fpath))

    rel_files.sort(key=lambda item: item[0])
    outer = hashlib.sha256()
    for rel, fpath in rel_files:
        if rel == "module.yaml":
            content = _canonical_manifest_bytes(fpath)
        else:
            content = fpath.read_bytes()
        file_digest = hashlib.sha256(content).hexdigest()
        outer.update(f"{rel}\0{len(content)}\0{file_digest}\n".encode("utf-8"))
    return outer.hexdigest()


def _walk_sorted(root: Path):
    import os

    for dirpath, dirnames, filenames in os.walk(root):
        yield Path(dirpath), dirnames, filenames


def _signing_payload(manifest: dict[str, Any], bundle_sha256: str, key_id: str) -> bytes:
    payload = {
        "algorithm": "ed25519",
        "key_id": key_id,
        "name": manifest.get("name"),
        "sha256": bundle_sha256,
        "version": manifest.get("version"),
    }
    return SIGNING_DOMAIN_SEPARATOR + json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _to_bytes(pem: bytes | str) -> bytes:
    return pem.encode("utf-8") if isinstance(pem, str) else bytes(pem)


def sign_manifest_bundle(
    manifest: dict[str, Any],
    directory: Path | str,
    private_key_pem: bytes | str,
    key_id: str,
) -> dict[str, Any]:
    """Compute bundle SHA-256 and return a copy of ``manifest`` signed with Ed25519."""
    if not isinstance(key_id, str) or not key_id.strip():
        raise ValueError("key_id must be a non-empty string")
    base_manifest = {k: v for k, v in manifest.items() if k != "signature"}
    errors = validate_manifest(base_manifest)
    if errors:
        raise ManifestValidationError(
            f"cannot sign invalid manifest: {'; '.join(errors)}",
            errors=errors,
        )

    private_key = load_pem_private_key(_to_bytes(private_key_pem), password=None)
    if not isinstance(private_key, Ed25519PrivateKey):
        raise ValueError("private_key_pem must be an Ed25519 private key")

    bundle_sha256 = compute_bundle_sha256(directory)
    payload = _signing_payload(base_manifest, bundle_sha256, key_id.strip())
    sig_bytes = private_key.sign(payload)
    sig_b64 = base64.b64encode(sig_bytes).decode("ascii")

    signed = deepcopy(base_manifest)
    signed["signature"] = {
        "algorithm": "ed25519",
        "sha256": bundle_sha256,
        "sig": sig_b64,
        "key_id": key_id.strip(),
    }
    return signed


def verify_manifest_signature(
    manifest: dict[str, Any],
    directory: Path | str,
    public_key_pem: bytes | str,
) -> tuple[bool, str]:
    """Verify a manifest's Ed25519 signature and bundle SHA-256 digest.

    Returns ``(ok: bool, reason: str)``.
    """
    if not isinstance(manifest, dict):
        return False, "manifest is not a mapping"
    sig_block = manifest.get("signature")
    if not isinstance(sig_block, dict):
        return False, "manifest has no signature block"

    sig_errors: list[str] = []
    _validate_signature(sig_block, sig_errors)
    if sig_errors:
        return False, f"invalid signature block: {'; '.join(sig_errors)}"

    try:
        public_key = load_pem_public_key(_to_bytes(public_key_pem))
    except Exception as exc:
        return False, f"failed to load public key: {exc}"
    if not isinstance(public_key, Ed25519PublicKey):
        return False, "public_key_pem must be an Ed25519 public key"

    try:
        actual_sha256 = compute_bundle_sha256(directory)
    except Exception as exc:
        return False, f"failed to hash module bundle: {exc}"

    expected_sha256 = sig_block["sha256"]
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        return False, f"bundle sha256 mismatch: expected {expected_sha256}, got {actual_sha256}"

    key_id = sig_block["key_id"]
    payload = _signing_payload(manifest, actual_sha256, key_id)
    try:
        sig_bytes = base64.b64decode(sig_block["sig"].encode("ascii"), validate=True)
        public_key.verify(sig_bytes, payload)
    except (InvalidSignature, ValueError):
        return False, "invalid ed25519 signature"

    return True, f"verified ed25519 signature (key_id={key_id})"
