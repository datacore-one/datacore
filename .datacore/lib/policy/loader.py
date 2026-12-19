"""Imperative shell: load and strictly validate policy.yaml files (fail-closed)."""
from __future__ import annotations

from pathlib import Path

import yaml

from .policy_engine import EFFECT_RANK, Rule

ALLOWED_LAYERS = frozenset({"guardrail", "git_ci", "capability"})
ALLOWED_KEYS = frozenset({
    "id", "layer", "effect", "tools", "actors", "path_globs", "restricted_hosts",
    "require_env", "git_subcommands", "branches", "enforce_space_isolation", "reason",
})


class PolicyLoadError(RuntimeError):
    """Raised whenever any policy file is unreadable or invalid (fail-closed)."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate mapping keys (fail-closed)."""


def _construct_unique_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    out: dict = {}
    for k_node, v_node in node.value:
        key = loader.construct_object(k_node, deep=deep)
        if key in out:
            raise PolicyLoadError(f"duplicate YAML mapping key: {key!r}")
        out[key] = loader.construct_object(v_node, deep=deep)
    return out


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _str_tuple(raw: dict, key: str, ctx: str) -> tuple[str, ...]:
    val = raw.get(key)
    if val is None:
        return ()
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise PolicyLoadError(f"{ctx}: '{key}' must be a list of strings")
    return tuple(val)


def _str_dict(raw: dict, key: str, ctx: str) -> dict[str, str]:
    val = raw.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise PolicyLoadError(f"{ctx}: '{key}' must be a mapping")
    return {str(k): str(v) for k, v in val.items()}


def _validate_header(raw: object, source: str) -> tuple[str, str, str]:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"].strip():
        raise PolicyLoadError(f"{source}: rule missing required string 'id'")
    ctx = f"{source}:{raw['id']}"
    unknown = set(raw) - ALLOWED_KEYS
    if unknown:
        raise PolicyLoadError(f"{ctx}: unknown keys {sorted(unknown)}")
    effect = str(raw.get("effect", "DENY")).upper()
    layer = str(raw.get("layer", "guardrail"))
    if effect not in EFFECT_RANK or layer not in ALLOWED_LAYERS:
        raise PolicyLoadError(f"{ctx}: invalid effect={effect!r} or layer={layer!r}")
    return raw["id"], layer, effect


def _parse_rule(raw: object, source: str) -> Rule:
    rid, layer, effect = _validate_header(raw, source)
    assert isinstance(raw, dict)
    ctx = f"{source}:{rid}"
    iso = raw.get("enforce_space_isolation", False)
    if not isinstance(iso, bool):
        raise PolicyLoadError(f"{ctx}: 'enforce_space_isolation' must be boolean")
    return Rule(
        id=rid, source=source, layer=layer, effect=effect,
        tools=_str_tuple(raw, "tools", ctx), actors=_str_tuple(raw, "actors", ctx),
        path_globs=_str_tuple(raw, "path_globs", ctx), restricted_hosts=_str_tuple(raw, "restricted_hosts", ctx),
        require_env=_str_dict(raw, "require_env", ctx), git_subcommands=_str_tuple(raw, "git_subcommands", ctx),
        branches=_str_tuple(raw, "branches", ctx), enforce_space_isolation=iso, reason=str(raw.get("reason", "")),
    )


def _load_file(path: Path, base: Path) -> list[Rule]:
    rel = path.relative_to(base).as_posix()
    try:
        raw_text = path.read_text(encoding="utf-8")
        doc = yaml.load(raw_text, Loader=_UniqueKeyLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PolicyLoadError(f"cannot read policy {rel}: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list):
        raise PolicyLoadError(f"{rel}: expected mapping with 'rules' list")
    return [_parse_rule(r, rel) for r in doc["rules"]]


def load_all(datacore_dir: Path) -> list[Rule]:
    """Load core/local policies plus declarative module policy.yaml files."""
    base = Path(datacore_dir)
    if not base.is_dir():
        raise PolicyLoadError(f"datacore_dir does not exist: {base}")
    files = sorted((base / "policy").glob("*.yaml")) if (base / "policy").is_dir() else []
    if (base / "modules").is_dir():
        files.extend(sorted((base / "modules").glob("*/policy.yaml")))
    if not files:
        raise PolicyLoadError(f"no policy files found under {base}")
    return [rule for path in files for rule in _load_file(path, base)]
