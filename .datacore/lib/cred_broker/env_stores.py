"""Env-file parsing, store discovery, duplicate detection, and cross-host parity."""

from __future__ import annotations

import glob as _glob
import hashlib
import os
from collections import Counter
from pathlib import Path
from typing import Callable

_CRED_WORDS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "PAT", "CREDENTIAL")

LEGACY_PER_SERVICE = (
    "Per-service files in .datacore/env/ (oura.env, gateio.env, forge.env, …) "
    "predate the assembled .env and are NOT written by sync. Where a variable "
    "appears in both, they are duplicates — OURA_PAT is in .env and oura.env "
    "today — and a reader that picks the per-service copy is reading whatever "
    "was last hand-edited. Resolution deliberately never returns one."
)

DEFAULT_STORES = (
    "{DATA}/.datacore/env/.env",
    "{DATA}/.datacore/env/local.env",
)
DEFAULT_EXTERNAL: tuple[str, ...] = ()
_STORE_CONFIG = "{DATA}/.datacore/config/credential-stores.yaml"


def fingerprint(value: str) -> str:
    """Truncated sha256 identifying a secret without revealing it."""
    return hashlib.sha256(value.encode()).hexdigest()[:12] if value else "(empty)"


def _line_key(line: str) -> str | None:
    s = line.strip()
    if s.startswith("export "):
        s = s[7:]
    if not s or s.startswith("#") or "=" not in s:
        return None
    return s.partition("=")[0].strip()


def _read_var(path: Path, var: str) -> str | None:
    """Last assignment of ``var`` in an env file (decision C2)."""
    try:
        text = path.read_text()
    except OSError:
        return None
    found = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("export "):
            s = s[7:]
        if s.startswith(var + "="):
            found = s.split("=", 1)[1].strip()
    if found is None:
        return None
    from env_utils import parse_env_value
    return parse_env_value(found)


def _read_keychain(service: str) -> str | None:
    """Read a token from macOS Keychain (JSON blob or raw string)."""
    import json as _json
    import subprocess
    try:
        raw = subprocess.run(
            ["security", "find-generic-password", "-s", service, "-w"],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        d = _json.loads(raw)
    except ValueError:
        return raw
    return (d.get("claudeAiOauth") or d).get("accessToken") or None


def _read_json_field(path: Path, field: str) -> str | None:
    import json as _json
    try:
        d = _json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return (d.get("claudeAiOauth") or d).get(field) or None


def load_store_config(data_dir: Path) -> dict:
    import yaml
    p = Path(_STORE_CONFIG.format(DATA=data_dir))
    try:
        return yaml.safe_load(p.read_text()) or {}
    except (OSError, ValueError):
        return {}


def expand_patterns(pats, data_dir: Path) -> set[Path]:
    out: set[Path] = set()
    home = Path.home()
    for pat in pats:
        out |= {Path(x) for x in _glob.glob(pat.format(DATA=data_dir, HOME=home))}
    return {p for p in out if p.is_file()}


def _env_keys(path: Path) -> list[str]:
    """Every key assigned in an env file, in file order, repeats kept."""
    try:
        text = path.read_text()
    except OSError:
        return []
    return [k for line in text.splitlines() if (k := _line_key(line)) is not None]


def duplicate_keys(path: Path) -> list[str]:
    """Sorted key names assigned more than once inside ONE env file."""
    return sorted(k for k, n in Counter(_env_keys(path)).items() if n > 1)


def within_store_duplicates(known_pats, data_dir: Path) -> list[tuple[Path, list[str]]]:
    """(store, duplicated keys) for every Datacore-owned store that has any."""
    out = []
    for path in sorted(expand_patterns(known_pats, data_dir)):
        keys = duplicate_keys(path)
        if keys:
            out.append((path, keys))
    return out


def _vars_in(path: Path) -> dict[str, str]:
    """Every assignment in an env file; duplicate keys take the LAST value."""
    vals: dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return vals
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("export "):
            s = s[7:]
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        vals[k.strip()] = v
    return vals


def is_cred_shaped(var: str, words: tuple[str, ...] = _CRED_WORDS) -> bool:
    upper = var.upper()
    return any(w in upper for w in words)


def find_unindexed(
    index_entries: list[dict],
    env_dir: Path,
    paths: list[Path] | None = None,
) -> list[tuple[Path, str]]:
    """Variables present on disk that no index entry claims."""
    known: set[str] = set()
    for c in index_entries:
        if c.get("var_name"):
            known.add(c["var_name"])
        known.update(c.get("vars") or [])
    targets = paths or [p for p in env_dir.glob("*.env")] + [env_dir / ".env"]
    out: list[tuple[Path, str]] = []
    for p in sorted(set(targets)):
        for var in _env_keys(p):
            if var not in known and is_cred_shaped(var):
                out.append((p, var))
    return out


def find_duplicates(known_pats, data_dir: Path) -> tuple[list, list]:
    """Return (divergent, redundant) credential copies across Datacore-owned stores."""
    owned = expand_patterns(known_pats, data_dir)
    seen: dict[str, list[tuple[Path, str]]] = {}
    for path in sorted(owned):
        for var, val in _vars_in(path).items():
            if is_cred_shaped(var):
                seen.setdefault(var, []).append((path, fingerprint(val)))
    divergent, redundant = [], []
    for var, places in sorted(seen.items()):
        if len(places) < 2:
            continue
        target = divergent if len({fp for _, fp in places}) > 1 else redundant
        target.append((var, places))
    return divergent, redundant


def find_external_namespace(known_pats, external_pats, data_dir: Path) -> list:
    """App-owned files holding variable names that overlap ours (informational)."""
    owned = expand_patterns(known_pats, data_dir)
    external = expand_patterns(external_pats, data_dir) - owned
    ours = {var for path in owned for var in _vars_in(path)}
    out = []
    for path in sorted(external):
        for var, val in _vars_in(path).items():
            if var in ours and is_cred_shaped(var, ("TOKEN", "KEY", "SECRET", "PAT")):
                out.append((var, path, fingerprint(val)))
    return out


def host_fingerprints(known_pats, data_dir: Path, env_dir: Path) -> dict[str, set]:
    """{VAR: {fingerprint, ...}} across fleet-shared Datacore stores."""
    local = os.path.realpath(str(env_dir / "local.env"))
    out: dict[str, set] = {}
    for path in sorted(expand_patterns(known_pats, data_dir)):
        if os.path.realpath(str(path)) == local:
            continue
        for var, val in _vars_in(path).items():
            if is_cred_shaped(var):
                out.setdefault(var, set()).add(fingerprint(val))
    return out


def host_scoped_vars(index: list[dict]) -> set[str]:
    """Variables declared ONLY by index entries that name explicit hosts."""
    scoped: set[str] = set()
    shared: set[str] = set()
    for c in index:
        names = {c.get("var_name")} | set(c.get("vars") or [])
        (scoped if c.get("hosts") else shared).update(n for n in names if n)
    return scoped - shared


def cross_host_divergence(per_host: dict, skip=frozenset()) -> list[tuple[str, list]]:
    """[(VAR, [(host, fingerprint), ...])] for variables differing across hosts."""
    by_var: dict[str, list] = {}
    for host, fps in sorted(per_host.items()):
        for var, vals in fps.items():
            if var in skip:
                continue
            for v in sorted(vals):
                by_var.setdefault(var, []).append((host, v))
    return [(var, rows) for var, rows in sorted(by_var.items()) if len({v for _, v in rows}) > 1]


def _parse_host_fp_file(path: str) -> dict[str, dict]:
    per_host: dict[str, dict] = {}
    for line in Path(path).read_text().splitlines():
        parts = line.split()
        if len(parts) == 3:
            per_host.setdefault(parts[0], {}).setdefault(parts[1], set()).add(parts[2])
    return per_host


def cmd_cross_host(path: str, index_fn: Callable[[], list[dict]]) -> int:
    """Read ``host VAR fingerprint`` lines; report variables that disagree."""
    per_host = _parse_host_fp_file(path)
    try:
        skip = host_scoped_vars(index_fn())
    except Exception:  # noqa: BLE001
        skip = set()
    div = cross_host_divergence(per_host, skip=skip)
    held = sorted({v for fps in per_host.values() for v in fps} & skip)
    if held:
        print(f"  not compared (host-scoped in the index): {', '.join(held)}")
    for var, rows in div:
        print(f"  *** {var} differs between machines: " + ", ".join(f"{h} {v}" for h, v in rows) + " ***")
    if not div:
        print(f"  every credential agrees across {len(per_host)} machine(s)")
    return 1 if div else 0
