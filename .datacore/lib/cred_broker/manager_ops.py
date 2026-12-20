"""Broker get, compare, doctor, verify cache, locking, and token adoption."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from .models import NA_NOTICE_PREFIX, VERIFY_CACHE_TTL_S, Credential


def cred_lock(key: str):
    """Exclusive per-credential file lock keyed on index ID."""
    @contextlib.contextmanager
    def held():
        lockdir = Path.home() / ".datacore" / "locks"
        lockdir.mkdir(parents=True, exist_ok=True)
        fh = open(lockdir / f"cred-{key.replace('/', '_')}.lock", "w")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    return held()


def full_entry(c: Credential) -> dict:
    extra = c.extra if isinstance(c.extra, dict) else {}
    return {
        **extra, "id": c.id, "name": c.name, "type": c.type,
        "provider": c.provider, "status": c.status,
    }


def verify_cache_path() -> Path:
    return Path.home() / ".datacore" / "state" / "creds-verified.json"


def verify_cache_ttl() -> int:
    try:
        return max(0, int(os.environ.get("DATACORE_CREDS_VERIFY_TTL", VERIFY_CACHE_TTL_S)))
    except ValueError:
        return 0


def verify_cache_key(key: str, var: str, value: str) -> tuple[str, str]:
    return f"{key}|{var}", hashlib.sha256(value.encode()).hexdigest()


def verify_cache_load() -> dict:
    try:
        data = json.loads(verify_cache_path().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def verify_cache_hit(key: str, var: str, value: str) -> bool:
    ttl = verify_cache_ttl()
    if ttl <= 0 or not value:
        return False
    slot, digest = verify_cache_key(key, var, value)
    rec = verify_cache_load().get(slot)
    if not isinstance(rec, dict) or rec.get("sha256") != digest:
        return False
    try:
        age = time.time() - float(rec.get("verified_at"))
    except (TypeError, ValueError):
        return False
    return 0 <= age < ttl


def verify_cache_store(key: str, var: str, value: str, ok: bool) -> None:
    if verify_cache_ttl() <= 0 and ok:
        return
    slot, digest = verify_cache_key(key, var, value)
    data = verify_cache_load()
    if ok:
        data[slot] = {"sha256": digest, "verified_at": time.time()}
    elif data.pop(slot, None) is None:
        return
    path = verify_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def other_hosts(ca, entry: dict) -> list[str]:
    me = ca.instance_name()
    hosts = entry.get("hosts") if isinstance(entry, dict) else None
    return [str(h) for h in (hosts or []) if str(h) not in (me, "local")]


def fleet_hint(ca, cred_id: str, entry: dict) -> str:
    others = other_hosts(ca, entry)
    if others:
        return (
            f"  this is ONE host's copy. {cred_id} is also declared on "
            f"{', '.join(others)}: compare every host's value before calling it "
            f"revoked -- `creds compare {cred_id}` (sha256 fingerprints over ssh, "
            "read-only, never a value). A copy that works on another host means "
            "this one is stale: distribute that value, nothing is revoked."
        )
    return (
        f"  no other host is declared for {cred_id}; before calling it revoked, "
        "compare with the value the provider's console shows (fingerprint: "
        f"`python3 .datacore/lib/credential_access.py get {cred_id}`)."
    )


def _handle_failed_verify(ca, cred_id: str, entry: dict, detail: str) -> int:
    print(f"{cred_id}: this host's value is DEAD ({detail}). Not served.", file=sys.stderr)
    print(fleet_hint(ca, cred_id, entry), file=sys.stderr)
    if entry.get("lifecycle") == "rotating":
        owner = entry.get("owner", "unresolved")
        mint = entry.get("mint_host", "unknown")
        print(f"  rotating: owner={owner} mint_host={mint} — renew there, not here.", file=sys.stderr)
    return 1


def _handle_na_verify(cred_id: str, detail: str, strict: bool) -> int | None:
    if strict:
        print(
            f"creds get: {cred_id}: NOT served, exit 3 — could not verify ({detail}); --strict refuses n-a",
            file=sys.stderr,
        )
        return 3
    print(
        f"{NA_NOTICE_PREFIX} {cred_id}: served UNVERIFIED on stdout, exit 0 — "
        f"{detail}. Use --strict to refuse n-a (exit 3).",
        file=sys.stderr,
    )
    return None


def run_get(ca, cred_id: str, consumer: str = "cli", no_verify: bool = False, strict: bool = False) -> int:
    """Serve a verified credential value on stdout (broker)."""
    try:
        entry = ca._entry(cred_id)
    except (ca.CredentialNotIndexed, ca.CredentialUnresolvable) as exc:
        print(f"{exc}", file=sys.stderr)
        return 1
    key = str(entry.get("id") or cred_id)
    with cred_lock(key):
        try:
            value = ca.get_value(cred_id, consumer=consumer)
        except (ca.CredentialNotIndexed, ca.CredentialUnresolvable) as exc:
            print(f"{exc}", file=sys.stderr)
            return 1
        var = ca._var_for(entry, cred_id)
        if not no_verify and not verify_cache_hit(key, var, value):
            state, detail = ca.verify_value(var, value, entry=entry)
            verify_cache_store(key, var, value, ok=(state == "ok"))
            if state == "FAIL":
                return _handle_failed_verify(ca, cred_id, entry, detail)
            if state != "ok":
                rc = _handle_na_verify(cred_id, detail, strict)
                if rc is not None:
                    return rc
        print(value)
        return 0


def _probe_remote_host(host: str, cred_id: str, timeout: int) -> str:
    try:
        r = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={min(timeout, 10)}", host,
             f"python3 ~/Data/.datacore/lib/credential_access.py get {shlex.quote(cred_id)}"],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )
        m = re.search(r"->\s*([0-9a-f]{12}|\(empty\))", r.stdout)
        return m.group(1) if m else f"unreadable (exit {r.returncode})"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"unreadable ({type(exc).__name__})"


def run_compare(ca, cred_id: str, timeout: int = 20) -> int:
    """Fingerprint a credential's value on every declared host, read-only."""
    try:
        entry = ca._entry(cred_id)
    except (ca.CredentialNotIndexed, ca.CredentialUnresolvable) as exc:
        print(f"{exc}", file=sys.stderr)
        return 2
    me = ca.instance_name()
    rows = []
    try:
        rows.append((me, ca.fingerprint(ca.get_value(cred_id, consumer="creds-compare"))))
    except Exception as exc:  # noqa: BLE001
        rows.append((me, f"unreadable ({str(exc)[:60]})"))
    for host in other_hosts(ca, entry):
        rows.append((host, _probe_remote_host(host, cred_id, timeout)))
    for host, fp in rows:
        print(f"  {host:16} {fp}")
    valid = [fp for _, fp in rows if re.fullmatch(r"[0-9a-f]{12}", fp)]
    if len(valid) < len(rows):
        print(f"\n  not every host could be read -- no conclusion about {cred_id}.")
        return 2
    if len(set(valid)) > 1:
        print(
            f"\n  the hosts hold DIFFERENT values: the key is not proven revoked. Probe "
            f"each host's copy (`creds doctor --id {cred_id}` there); the one that works "
            "is the current value, and the others are stale copies to replace with it."
        )
        return 1
    print("\n  every host holds the same value.")
    return 0


def _doctor_row(ca, c: Credential) -> tuple[str, str, str]:
    var = c.extra.get("var_name") or (c.extra.get("vars") or [None])[0]
    if not var:
        return "n-a", c.id, "file-based credential; no env var to probe"
    try:
        value = ca.get_value(c.id, consumer="creds-doctor")
    except Exception as exc:  # noqa: BLE001
        scoped = ca.in_scope(c.extra if isinstance(c.extra, dict) else {})
        if scoped is False:
            return "n-a", c.id, f"not scoped to instance '{ca.instance_name()}'"
        return "FAIL", c.id, f"unreadable: {str(exc)[:70]}"
    state, detail = ca.verify_value(var, value, entry=full_entry(c))
    if state == "FAIL":
        warn = ca.replication_warning({**(c.extra if isinstance(c.extra, dict) else {}), "id": c.id})
        if warn:
            detail = f"{detail[:60]} — {warn}"
    return state, c.id, detail


def _wanted_vars(only) -> set[str] | None:
    if only is None:
        return None
    wanted: set[str] = set()
    for c in only:
        extra = c.extra if isinstance(c.extra, dict) else {}
        if extra.get("var_name"):
            wanted.add(extra["var_name"])
        wanted.update(v for v in (extra.get("vars") or []) if v)
    return wanted


def warn_duplicate_keys(ca, only=None) -> None:
    wanted = _wanted_vars(only)
    rows = []
    for path, keys in ca.within_store_duplicates():
        filtered = [k for k in keys if wanted is None or k in wanted]
        if filtered:
            rows.append((path, filtered))
    if not rows:
        return
    print("\n  WARNING: keys duplicated within one store (the LAST line wins; delete the earlier ones):")
    for path, keys in rows:
        print(f"    {path}: {', '.join(keys)}")


def _print_doctor_report(ca, creds: list[Credential], rows: list[tuple[str, str, str]]) -> int:
    ok = sum(1 for r in rows if r[0] == "ok")
    fail = sum(1 for r in rows if r[0] == "FAIL")
    na = len(rows) - ok - fail
    order = {"FAIL": 0, "n-a": 1, "ok": 2}
    for state, cid, detail in sorted(rows, key=lambda r: order[r[0]]):
        print(f"  {state:5} {cid:32} {detail[:70]}")
    print(f"\n  ok {ok}   FAIL {fail}   n-a {na}   ({na} could not be determined — not counted as passing)")
    by_id = {c.id: c for c in creds}
    for state, cid, _ in rows:
        if state == "FAIL" and cid in by_id:
            print(f"\n  FAIL {cid}:\n{fleet_hint(ca, cid, full_entry(by_id[cid]))}")
    return fail


def run_doctor(ca, index, index_path: Path, cred_id: str | None = None) -> int:
    """Liveness check for every indexed credential (ok / FAIL / n-a)."""
    if index is None:
        print(f"no credential index at {index_path}")
        return 2
    creds = [c for c in index.credentials if not cred_id or c.id == cred_id]
    if not creds:
        print(f"no credential matching {cred_id!r}")
        return 2
    rows = [_doctor_row(ca, c) for c in creds]
    fail = _print_doctor_report(ca, creds, rows)
    warn_duplicate_keys(ca, creds if cred_id else None)
    return 1 if fail else 0


def _read_stdin_token() -> str | None:
    if sys.stdin.isatty():
        print("  paste the token from `claude setup-token`, then Ctrl-D:", file=sys.stderr)
    token = sys.stdin.read().strip()
    if not token:
        print("no token on stdin", file=sys.stderr)
        return None
    if not re.fullmatch(r"[A-Za-z0-9._\-]+", token):
        print("that does not look like a token (unexpected characters)", file=sys.stderr)
        return None
    return token


def _check_adopt_ownership(ca, cred_id: str, entry: dict) -> bool:
    me = ca.instance_name()
    allowed_hosts = entry.get("hosts")
    if allowed_hosts and me not in allowed_hosts:
        print(
            f"{cred_id} is not for this instance ({me}). Declared hosts: "
            f"{', '.join(allowed_hosts)}. Refusing — installing it here "
            "would create a copy that cannot refresh itself.",
            file=sys.stderr,
        )
        return False
    mint = (entry.get("mint_host") or "").strip()
    if mint and mint != me and (entry.get("lifecycle") or "") == "rotating":
        print(
            f"{cred_id} declares mint_host={mint!r} but this instance is {me!r}. "
            f"A rotating credential must be minted where it is owned: if you minted it on {me}, "
            f"add {me} to mint_host or re-mint on {mint}. Refusing rather than joining a shared "
            "single-use refresh chain.",
            file=sys.stderr,
        )
        return False
    return True


def run_adopt_token(ca, cred_id: str = "claude-code-oauth") -> int:
    """Install a freshly minted token from stdin into its declared json: store."""
    token = _read_stdin_token()
    if token is None:
        return 2
    try:
        entry = ca._entry(cred_id)
    except Exception as exc:  # noqa: BLE001
        print(f"{exc}", file=sys.stderr)
        return 1
    if not _check_adopt_ownership(ca, cred_id, entry):
        return 1
    with cred_lock(str(entry.get("id") or cred_id)):
        store = ca._store_for(entry)
        if not store.startswith("json:"):
            print(f"{cred_id} declares storage {store!r}; adopt-token only handles a json: store", file=sys.stderr)
            return 1
        path = Path(store.split(":", 1)[1]).expanduser()
        state, _detail = ca.verify_value("CLAUDE_CODE_OAUTH_TOKEN", token)
        if state != "ok":
            print(f"  candidate token not verified ({state}); store unchanged", file=sys.stderr)
            return 1
        from credential_store import adopt_oauth_token
        try:
            old = adopt_oauth_token(path, token)
        except (OSError, ValueError) as exc:
            print(f"  credential update failed ({type(exc).__name__}); preserve the store and backups", file=sys.stderr)
            return 1
        print(f"  wrote {ca.fingerprint(old)} -> {ca.fingerprint(token)}  {path}", file=sys.stderr)
        return 0
