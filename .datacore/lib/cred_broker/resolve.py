"""Index loading, scope resolution, read attestation, and value fetching."""

from __future__ import annotations

import datetime as _dt
import json
import os
import platform as _plat
from pathlib import Path
from typing import Callable

from .env_stores import _read_json_field, _read_keychain, _read_var, fingerprint


class CredentialNotIndexed(KeyError):
    """The name is not in the index — deliberately fatal."""


class CredentialUnresolvable(FileNotFoundError):
    """Indexed, but the file its scope implies is not present on this host."""


def load_index(index_path: Path) -> list[dict]:
    import yaml
    if not index_path.is_file():
        raise CredentialUnresolvable(f"no credential index at {index_path}")
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    return (yaml.load(index_path.read_text(), Loader=loader) or {}).get("credentials") or []  # noqa: S506


def find_entry(entries: list[dict], name: str, index_name: str = "credential-index.yaml") -> dict:
    """Find by id, var_name, or any member of vars."""
    want = name.strip()
    for c in entries:
        if want == c.get("id") or want == c.get("var_name") or want in (c.get("vars") or []):
            return c
    raise CredentialNotIndexed(
        f"{want!r} is not in {index_name}. Add it with `creds add` — a credential "
        "that is not indexed cannot be located, verified, or audited, and this "
        "refusal is what keeps that true."
    )


def var_for(entry: dict, name: str) -> str:
    """The variable the caller asked for, or the entry's primary when asked by id."""
    want = name.strip()
    if want == entry.get("var_name") or want in (entry.get("vars") or []):
        return want
    return entry.get("var_name") or (entry.get("vars") or [name])[0]


def store_for(entry: dict) -> str:
    """Declared store for the current platform."""
    if _plat.system() != "Darwin" and entry.get("storage_linux"):
        return str(entry["storage_linux"]).strip()
    return str(entry.get("storage") or "").strip()


def instance_name(env_dir: Path, secrets_dir: Path) -> str:
    """Identify which instance this host is for scope-aware reporting."""
    if os.environ.get("DATACORE_INSTANCE"):
        return os.environ["DATACORE_INSTANCE"]
    for cand in (env_dir / ".instance", secrets_dir / ".instance"):
        try:
            return cand.read_text().strip()
        except OSError:
            continue
    return "local"


def granted_scopes(env_dir: Path, secrets_dir: Path) -> tuple[set, set] | None:
    """(spaces, projects) this instance may hold, or None if undeclared."""
    import yaml
    man = secrets_dir / "instances" / f"{instance_name(env_dir, secrets_dir)}.yaml"
    try:
        d = yaml.safe_load(man.read_text()) or {}
    except OSError:
        return None
    return set(d.get("spaces") or []), set(d.get("projects") or [])


def in_scope(entry: dict, env_dir: Path, secrets_dir: Path) -> bool | None:
    """Whether this credential belongs on this instance."""
    hosts = entry.get("hosts")
    if hosts:
        return instance_name(env_dir, secrets_dir) in hosts
    g = granted_scopes(env_dir, secrets_dir)
    if g is None:
        return None
    spaces, projects = g
    if "all" in spaces:
        return True
    scope = (entry.get("scope") or "global").strip()
    if scope in ("global", "instance", "instance-local"):
        return True
    if scope == "space":
        return (entry.get("space") or "") in spaces
    if scope == "project":
        return (entry.get("project") or "") in projects
    return None


def _resolve_declared_store(store: str) -> tuple[Path, str]:
    where = Path(store) if store.startswith(("keychain:", "json:")) else Path(store).expanduser()
    return where, f"storage={store} (declared, not assembled by sync)"


def resolve_entry(entry: dict, name: str, env_dir: Path, secrets_dir: Path) -> tuple[Path, str]:
    """Return (path, why) for an already-located credential index entry."""
    store = store_for(entry)
    if store:
        return _resolve_declared_store(store)
    scope = (entry.get("scope") or "global").strip()
    space = (entry.get("space") or "").strip()
    local = env_dir / "local.env"
    if local.is_file() and _read_var(local, var_for(entry, name)) is not None:
        return local, f"instance-local override ({instance_name(env_dir, secrets_dir)}) — wins over scope={scope}"
    if scope in ("instance", "instance-local"):
        return local, "scope=instance-local -> this host only, not assembled"
    if scope == "space" and not space:
        raise CredentialUnresolvable(
            f"{name!r} declares scope=space with no `space:` field — "
            "unresolvable by design rather than by guess"
        )
    suffix = f" space={space}" if space else ""
    return env_dir / ".env", f"scope={scope}{suffix} -> assembled by sync.sh into the single .env"


def replication_warning(entry: dict) -> str | None:
    if entry.get("replicable") is False:
        hint = f" (mint_host: {entry['mint_host']})" if entry.get("mint_host") else ""
        return (
            f"{entry.get('id')} is NOT replicable: single-use refresh means a "
            f"copied value is revoked the moment another host refreshes. Mint per host{hint}."
        )
    return None


def today_iso() -> str:
    return _dt.date.today().isoformat()


def first_read_today(
    state_path: Path, ref: str, consumer: str, fp: str, today_fn: Callable[[], str] = today_iso
) -> bool:
    """True when this read must be attested; persists a once-per-day dedup record."""
    key, today = f"{ref}|{consumer}|{fp}", today_fn()
    try:
        seen = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    if seen.get(key) == today:
        return False
    seen = {k: v for k, v in seen.items() if v == today}
    seen[key] = today
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(seen, sort_keys=True), encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError:
        pass
    return True


def read_from_store(entry: dict, path: Path, var: str) -> str | None:
    store = store_for(entry)
    if store.startswith("keychain:"):
        return _read_keychain(store.split(":", 1)[1])
    if store.startswith("json:"):
        return _read_json_field(
            Path(store.split(":", 1)[1]).expanduser(),
            entry.get("storage_field") or "accessToken",
        )
    return _read_var(path, var)


def get_value_for_entry(
    entry: dict,
    name: str,
    path: Path,
    why: str,
    *,
    consumer: str,
    first_read_fn: Callable[[str, str, str], bool],
    attest_fn: Callable,
) -> str:
    var = var_for(entry, name)
    value = read_from_store(entry, path, var)
    ref, fp = str(entry.get("id") or name), fingerprint(value or "")
    if first_read_fn(ref, consumer or "unspecified", fp):
        attest_fn(
            "credential.read", ref=ref,
            detail=f"{var} from {path} ({why}) by {consumer or 'unspecified'} -> {fp}",
        )
    if value is None:
        raise CredentialUnresolvable(
            f"{name!r} resolves to {path} ({why}) but {var} is not set there. "
            "Run `creds sync` — do NOT search for another copy, which is how "
            "stale duplicates get adopted."
        )
    return value
