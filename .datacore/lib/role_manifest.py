"""Unified role.yaml / module.yaml manifest schema for operating_mode and authority_policy.

Shared by solo Datacore, Docker Compose fleets, and K3s/KEDA enterprise hosts so
every runtime reads one validated role and authority contract.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import yaml

ROLE_ID_RE = re.compile(r"^[a-z0-9]+(?:[.-][a-z0-9]+)*\Z")
_OPEN_FENCE_RE = re.compile(r"^---[ \t]*\Z")
_CLOSE_FENCE_RE = re.compile(r"^(?:---|\.\.\.)[ \t]*\Z")

OPERATING_MODES: frozenset[str] = frozenset({
    "resident",
    "periodic",
    "on-demand",
})

AUTHORITY_BOOL_KEYS: frozenset[str] = frozenset({
    "can_spend",
    "can_communicate_externally",
    "can_merge",
    "can_deploy",
})

AUTHORITY_LIST_KEYS: frozenset[str] = frozenset({
    "approval_required",
    "allowed_effects",
    "denied_effects",
})

AUTHORITY_POLICY_KEYS: frozenset[str] = (
    AUTHORITY_BOOL_KEYS | AUTHORITY_LIST_KEYS | frozenset({"max_spend_usd", "escalates_to"})
)


class RoleManifestError(ValueError):
    """Raised when a role manifest fails YAML parsing or schema validation."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = list(errors or [message])


def validate_operating_mode(value: Any, errors: list[str], field: str = "operating_mode") -> None:
    if not isinstance(value, str) or value not in OPERATING_MODES:
        allowed = ", ".join(sorted(OPERATING_MODES))
        errors.append(f"{field} must be one of ({allowed}), got {value!r}")


def _validate_policy_strings(value: Any, path: str, errors: list[str]) -> None:
    if not isinstance(value, list):
        errors.append(f"{path} must be a list of non-empty strings")
        return
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{path}[{idx}] must be a non-empty string")
        elif any(ch.isspace() for ch in item) or item.strip() == "*":
            errors.append(f"{path}[{idx}] must not contain whitespace or bare '*': {item!r}")


def _validate_spend_bounds(policy: dict[str, Any], field: str, errors: list[str]) -> None:
    val = policy.get("max_spend_usd")
    if val is None:
        return
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
        errors.append(f"{field}.max_spend_usd must be a non-negative finite number, got {val!r}")
        return
    if val > 0 and policy.get("can_spend") is not True:
        errors.append(f"{field}.max_spend_usd cannot be positive unless can_spend is true")


def _validate_policy_flags_and_lists(policy: dict[str, Any], field: str, errors: list[str]) -> None:
    for key in sorted(AUTHORITY_BOOL_KEYS):
        val = policy.get(key)
        if val is not None and not isinstance(val, bool):
            errors.append(f"{field}.{key} must be a boolean")
    for key in sorted(AUTHORITY_LIST_KEYS):
        val = policy.get(key)
        if val is not None:
            _validate_policy_strings(val, f"{field}.{key}", errors)


def _unknown_policy_keys(policy: dict[str, Any]) -> list[str]:
    bad: list[str] = []
    for key in policy:
        if not isinstance(key, str):
            bad.append(repr(key))
        elif key not in AUTHORITY_POLICY_KEYS:
            bad.append(key)
    return sorted(bad)


def validate_authority_policy(
    policy: Any, errors: list[str], field: str = "authority_policy"
) -> None:
    if not isinstance(policy, dict):
        errors.append(f"{field} must be a mapping")
        return
    unknown = _unknown_policy_keys(policy)
    if unknown:
        errors.append(f"{field} contains unknown keys: {', '.join(unknown)}")
    _validate_policy_flags_and_lists(policy, field, errors)
    _validate_spend_bounds(policy, field, errors)
    esc = policy.get("escalates_to")
    if esc is not None and (not isinstance(esc, str) or not esc.strip() or any(ch.isspace() for ch in esc)):
        errors.append(f"{field}.escalates_to must be a non-empty identifier without whitespace")


def validate_role_manifest(data: Any) -> list[str]:
    """Validate a parsed role.yaml or role-template frontmatter dict."""
    if not isinstance(data, dict):
        return ["role manifest root must be a mapping"]
    errors: list[str] = []
    role_id = data.get("role")
    if not isinstance(role_id, str) or not ROLE_ID_RE.fullmatch(role_id):
        errors.append(f"role must be a valid lowercase identifier, got {role_id!r}")
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append("title must be a non-empty string")
    if data.get("operating_mode") is not None:
        validate_operating_mode(data["operating_mode"], errors)
    if data.get("authority_policy") is not None:
        validate_authority_policy(data["authority_policy"], errors)
    return errors


def _frontmatter_block(raw: str, path: Path) -> str:
    lines = raw.lstrip("\ufeff").splitlines()
    idx = 0
    while idx < len(lines) and (not lines[idx].strip() or lines[idx].strip().startswith("<!--")):
        idx += 1
    if idx >= len(lines) or not _OPEN_FENCE_RE.match(lines[idx]):
        raise RoleManifestError(f"role markdown missing YAML frontmatter: {path}")
    for end in range(idx + 1, len(lines)):
        if _CLOSE_FENCE_RE.match(lines[end]):
            return "\n".join(lines[idx + 1 : end])
    raise RoleManifestError(f"unterminated YAML frontmatter in {path}")


def _extract_yaml_payload(path: Path) -> Any:
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() in (".yaml", ".yml"):
        return yaml.safe_load(raw)
    return yaml.safe_load(_frontmatter_block(raw, path))


def load_role_manifest(path: str | Path, *, validate: bool = True) -> dict[str, Any]:
    """Load and optionally validate a standalone ``role.yaml`` or role ``.md`` frontmatter."""
    p = Path(path)
    if not p.is_file():
        raise RoleManifestError(f"role manifest not found: {p}")
    try:
        data = _extract_yaml_payload(p)
    except RoleManifestError:
        raise
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise RoleManifestError(f"failed to parse role manifest {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise RoleManifestError(f"role manifest {p} must be a YAML mapping")
    if validate:
        errors = validate_role_manifest(data)
        if errors:
            raise RoleManifestError(
                f"invalid role manifest {p}: {'; '.join(errors)}", errors=errors
            )
    return data
