#!/usr/bin/env python3
"""The one way to locate and read a credential. Guessing is the bug it removes.

Thin CLI and compatibility facade over :mod:`cred_broker`
(``env_stores``, ``resolve``, ``verify``, ``retire``).
"""
# ruff: noqa: E402, F401

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from secret_http import urlopen as _secret_urlopen

from cred_broker import env_stores as _es
from cred_broker import resolve as _res
from cred_broker import retire as _ret
from cred_broker import verify as _ver
from cred_broker.env_stores import (
    DEFAULT_EXTERNAL,
    DEFAULT_STORES,
    LEGACY_PER_SERVICE,
    _CRED_WORDS,
    _STORE_CONFIG,
    _env_keys,
    _line_key,
    _read_json_field,
    _read_keychain,
    _read_var,
    _vars_in,
    cross_host_divergence,
    duplicate_keys,
    fingerprint,
    host_scoped_vars,
)
from cred_broker.resolve import (
    CredentialNotIndexed,
    CredentialUnresolvable,
    replication_warning,
    store_for as _store_for,
    var_for as _var_for,
)
from cred_broker.retire import _is_oneshot, _prune_file
from cred_broker.verify import NO_PROBE, OAUTH1_SETS, VERIFIERS, _entry_verifier

try:
    from datacore.ledger import attest
except Exception:  # noqa: BLE001 — attestation must never gate credential access
    def attest(*_a, **_k):  # type: ignore[misc]
        return None

DATA = Path(os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))
SECRETS = DATA / ".datacore" / "secrets"
ENV = DATA / ".datacore" / "env"
INDEX = SECRETS / "credential-index.yaml"
READ_ATTEST_STATE = Path.home() / ".datacore" / "state" / "credential-read-attested.json"
SYSTEMD_UNIT_DIRS = dict(_ret.SYSTEMD_UNIT_DIRS)


def _index() -> list[dict]:
    return _res.load_index(INDEX)


def _entry(name: str) -> dict:
    return _res.find_entry(_index(), name, INDEX.name)


def instance_name() -> str:
    return _res.instance_name(ENV, SECRETS)


def granted_scopes() -> tuple[set, set] | None:
    return _res.granted_scopes(ENV, SECRETS)


def in_scope(entry: dict) -> bool | None:
    return _res.in_scope(entry, ENV, SECRETS)


def resolve(name: str) -> tuple[Path, str]:
    return _res.resolve_entry(_entry(name), name, ENV, SECRETS)


def _today() -> str:
    return _res.today_iso()


def _first_read_today(ref: str, consumer: str, fp: str) -> bool:
    return _res.first_read_today(READ_ATTEST_STATE, ref, consumer, fp, today_fn=_today)


def get_value(name: str, *, consumer: str = "") -> str:
    entry = _entry(name)
    path, why = resolve(name)
    return _res.get_value_for_entry(
        entry, name, path, why, consumer=consumer,
        first_read_fn=_first_read_today, attest_fn=attest,
    )


def unindexed(paths: list[Path] | None = None) -> list[tuple[Path, str]]:
    try:
        entries = _index()
    except CredentialUnresolvable:
        return []
    return _es.find_unindexed(entries, ENV, paths)


def _store_config() -> dict:
    return _es.load_store_config(DATA)


def KNOWN_STORES() -> tuple:
    return tuple(_store_config().get("stores") or DEFAULT_STORES)


def EXTERNAL_STORES() -> tuple:
    return tuple(_store_config().get("external") or DEFAULT_EXTERNAL)


def _expand(pats) -> set[Path]:
    return _es.expand_patterns(pats, DATA)


def _store_paths() -> list[Path]:
    return sorted(_expand(tuple(KNOWN_STORES()) + tuple(EXTERNAL_STORES())))


def within_store_duplicates() -> list[tuple[Path, list[str]]]:
    return _es.within_store_duplicates(KNOWN_STORES(), DATA)


def duplicates() -> tuple[list, list]:
    return _es.find_duplicates(KNOWN_STORES(), DATA)


def external_namespace() -> list:
    return _es.find_external_namespace(KNOWN_STORES(), EXTERNAL_STORES(), DATA)


def _oauth1_probe(entry: dict, primary_var: str, value: str, timeout: int = 25) -> tuple[str, str]:
    return _ver.oauth1_probe(entry, primary_var, value, resolve, timeout, _secret_urlopen)


def verify_value(var: str, value: str, timeout: int = 25, entry: dict | None = None) -> tuple[str, str]:
    return _ver.verify_value(
        var, value, timeout=timeout, entry=entry,
        resolve_fn=resolve, urlopen_fn=_secret_urlopen,
    )


def test_divergent() -> int:
    return _ver.run_test_divergent(duplicates, verify_value)


def env_consumers_split(changed, unit_dirs: dict | None = None) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    return _ret.env_consumers_split(changed, unit_dirs=unit_dirs, default_dirs=SYSTEMD_UNIT_DIRS)


def env_consumers(changed, unit_dirs: dict | None = None) -> list[tuple[str, str]]:
    return env_consumers_split(changed, unit_dirs)[0]


def retire_absent(previous_keys, *, env_replaced: bool = True, unit_dirs: dict | None = None) -> dict:
    return _ret.retire_absent(
        previous_keys, env_dir=ENV, data_dir=DATA, known_pats=KNOWN_STORES(),
        attest_fn=attest, env_replaced=env_replaced,
        unit_dirs=unit_dirs, default_unit_dirs=SYSTEMD_UNIT_DIRS,
    )


def _cmd_retire(previous_keys_file: str, env_replaced: bool) -> int:
    return _ret.cmd_retire(previous_keys_file, env_replaced, retire_absent)


def host_fingerprints() -> dict[str, set]:
    return _es.host_fingerprints(KNOWN_STORES(), DATA, ENV)


def _cmd_cross_host(path: str) -> int:
    return _es.cmd_cross_host(path, _index)


def _print_external(ext: list) -> None:
    if not ext:
        return
    print(f"\n  {len(ext)} name collision(s) with app-owned config — NOT our drift:")
    for var, path, fp in ext:
        print(f"    {var:30} {fp}  {path}")
    print("    (a different credential that shares a variable name)")


def _cmd_duplicates() -> int:
    div, red = duplicates()
    ext = external_namespace()
    if not div and not red:
        print("  no credential appears in more than one Datacore-owned store")
        _print_external(ext)
        return 0
    if div:
        print(f"  {len(div)} DIVERGENT — copies disagree, and which one is read is not knowable here:")
        for var, places in div:
            print(f"    {var}")
            for path, fp in places:
                print(f"      {fp}  {path}")
    _print_external(ext)
    if red:
        print(f"\n  {len(red)} redundant — copies agree today, divergent the next time one changes:")
        for var, places in red:
            print(f"    {var:34} in {len(places)} stores")
            for path, fp in places:
                print(f"      {fp}  {path}")
    return 1 if div else 0


def _cmd_unindexed() -> int:
    rows = unindexed()
    if not rows:
        print("  every credential-shaped variable on disk is indexed")
        return 0
    print(f"  {len(rows)} credential-shaped variable(s) NOT in the index:")
    for p, var in rows:
        print(f"    {var:34} {p}")
    print("\n  An unindexed credential cannot be located, verified or audited.\n  Add each with `creds add`.")
    return 1


def _cmd_fingerprints() -> int:
    for var, fps in sorted(host_fingerprints().items()):
        for f in sorted(fps):
            print(f"FP {var} {f}")
    return 0


def _cmd_lookup(op: str, name: str, consumer: str) -> int:
    if not name:
        print("  a credential name is required", file=sys.stderr)
        return 2
    try:
        if op == "resolve":
            path, why = resolve(name)
            print(f"  {name}\n    path: {path}\n    why : {why}\n    exists: {path.is_file()}")
            return 0
        value = get_value(name, consumer=consumer)
        print(f"  {name} -> {fingerprint(value)}  (value not printed)")
        return 0
    except (CredentialNotIndexed, CredentialUnresolvable) as exc:
        print(f"  {exc}", file=sys.stderr)
        return 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("op", choices=[
        "resolve", "get", "unindexed", "duplicates", "test-divergent",
        "retire", "fingerprints", "cross-host",
    ])
    ap.add_argument("name", nargs="?", default="")
    ap.add_argument("--consumer", default="cli")
    ap.add_argument("--previous-keys", default="", help="retire: file of variable names delivered last time")
    ap.add_argument("--env-replaced", action="store_true", help="retire: the assembled .env was replaced in this run")
    a = ap.parse_args()
    dispatch = {
        "test-divergent": test_divergent,
        "retire": lambda: _cmd_retire(a.previous_keys, a.env_replaced),
        "fingerprints": _cmd_fingerprints,
        "cross-host": lambda: _cmd_cross_host(a.name),
        "duplicates": _cmd_duplicates,
        "unindexed": _cmd_unindexed,
    }
    if a.op in dispatch:
        return dispatch[a.op]()
    return _cmd_lookup(a.op, a.name, a.consumer)


if __name__ == "__main__":
    raise SystemExit(main())
