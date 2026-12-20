#!/usr/bin/env python3
"""Credential Manager — Query, search, audit, broker, and rotate credentials (DIP-0018).

Thin CLI and compatibility facade over :mod:`cred_broker`
(``models``, ``manager_ops``, ``manager_store``).
"""
# ruff: noqa: E402, F401

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

_LIB = str(Path(__file__).resolve().parent)
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from cred_broker import manager_ops as _ops
from cred_broker import manager_store as _store
from cred_broker.models import (
    GET_EPILOG,
    NA_NOTICE_PREFIX,
    PROVIDER_PATTERNS,
    ROTATION_DAYS,
    VERIFY_CACHE_TTL_S,
    AuditIssue,
    AuditResult,
    Credential,
    CredentialIndex,
    LocationEntry,
    RotationEntry,
    RotationIndex,
)


class CredentialManager:
    """CLI operations for credential management."""

    VALID_TIERS = _store.VALID_TIERS
    VALID_STATUSES = _store.VALID_STATUSES
    STORE_PATTERNS = _store.STORE_PATTERNS

    def __init__(self, data_dir: str = None):
        self.data_dir = Path(data_dir or os.environ.get("DATACORE_ROOT", os.path.expanduser("~/Data")))
        self.index_path = self.data_dir / ".datacore" / "secrets" / "credential-index.yaml"
        self.example_path = self.data_dir / ".datacore" / "specs" / "credential-index.yaml.example"

    def _load_index(self) -> Optional[CredentialIndex]:
        return CredentialIndex(self.index_path) if self.index_path.exists() else None

    def _access(self):
        lib_dir = str(Path(__file__).resolve().parent)
        if lib_dir not in sys.path:
            sys.path.insert(0, lib_dir)
        import credential_access as ca  # noqa: PLC0415
        return ca

    def _print_bootstrap(self) -> None:
        print(
            f"Credential index not found.\n\nTo set up, copy the example template:\n"
            f"  cp {self.example_path} {self.index_path}\n\n"
            f"Then edit {self.index_path} with your credentials.\nSee DIP-0018 for schema documentation."
        )

    def _with_index(self, fn) -> int:
        index = self._load_index()
        if index is None:
            self._print_bootstrap()
            return 1
        return fn(index)

    def cmd_list(self, category: str = None, tier: str = None, fmt: str = "table") -> int:
        return self._with_index(lambda idx: _store.run_list(idx, category=category, tier=tier, fmt=fmt))

    def cmd_show(self, cred_id: str) -> int:
        return self._with_index(lambda idx: _store.run_show(idx, cred_id))

    def cmd_search(self, query: str) -> int:
        return self._with_index(lambda idx: _store.run_search(idx, query))

    def cmd_audit(self) -> int:
        return self._with_index(lambda idx: _store.run_audit(idx, self.data_dir))

    def cmd_rotate(self, credential: str = None, all_creds: bool = False,
                   bootstrap: bool = False, fmt: str = "text") -> int:
        return _store.run_rotate(self.data_dir, credential, all_creds, bootstrap, fmt)

    def cmd_get(self, cred_id: str, consumer: str = "cli",
                no_verify: bool = False, strict: bool = False) -> int:
        return _ops.run_get(self._access(), cred_id, consumer=consumer, no_verify=no_verify, strict=strict)

    def cmd_compare(self, cred_id: str, timeout: int = 20) -> int:
        return _ops.run_compare(self._access(), cred_id, timeout=timeout)

    def cmd_doctor(self, cred_id: str = None) -> int:
        return _ops.run_doctor(self._access(), self._load_index(), self.index_path, cred_id=cred_id)

    def cmd_adopt_token(self, cred_id: str = "claude-code-oauth") -> int:
        return _ops.run_adopt_token(self._access(), cred_id)

    def cmd_sync(self, instance: str = None) -> int:
        return _store.run_sync(self.data_dir, instance=instance)

    def cmd_add(self, cred_id: str, var_name: str = None, value: str = None,
                scope: str = None, space: str = None, project: str = None,
                tier: str = None, category: str = None, provider: str = None,
                description: str = None, existing: bool = False, overwrite: bool = False) -> int:
        return _store.run_add(
            self.data_dir, self.cmd_sync, cred_id, var_name=var_name, value=value,
            scope=scope, space=space, project=project, tier=tier, category=category,
            provider=provider, description=description, existing=existing, overwrite=overwrite,
        )

    _cred_lock = staticmethod(_ops.cred_lock)
    _full_entry = staticmethod(_ops.full_entry)
    _verify_cache_path = staticmethod(_ops.verify_cache_path)
    _verify_cache_ttl = staticmethod(_ops.verify_cache_ttl)
    _verify_cache_key = staticmethod(_ops.verify_cache_key)
    _verify_cache_load = staticmethod(_ops.verify_cache_load)
    _verify_cache_hit = staticmethod(_ops.verify_cache_hit)
    _verify_cache_store = staticmethod(_ops.verify_cache_store)
    _other_hosts = staticmethod(_ops.other_hosts)
    _fleet_hint = staticmethod(_ops.fleet_hint)
    _warn_duplicate_keys = staticmethod(_ops.warn_duplicate_keys)
    _git_secrets = staticmethod(_store.git_secrets)
    _commit_store_edits = staticmethod(_store.commit_store_edits)
    _instance_label = staticmethod(_store.instance_label)
    _bootstrap_rotation = staticmethod(_store.bootstrap_rotation)
    _detect_provider = staticmethod(_store.detect_provider)
    _rotation_age = staticmethod(_store.rotation_age)
    _print_rotation_summary = staticmethod(_store.print_rotation_summary)
    _cred_to_dict = staticmethod(_store.cred_to_dict)

    def _push_store(self, secrets_dir: Path, committed: list[str] = None) -> int:
        return _store.push_store(secrets_dir)

    def _overwrite(self, secrets_dir, cred_id: str, value: str = None, var_name: str = None) -> int:
        return _store.run_overwrite(self.data_dir, self.cmd_sync, secrets_dir, cred_id, value, var_name)

    def _sync_after_write(self) -> int:
        return _store.sync_after_write(self.data_dir, self.cmd_sync)


def _add_query_subparsers(sub) -> None:
    lp = sub.add_parser("list", help="List credentials")
    lp.add_argument("--category", help="Filter by category")
    lp.add_argument("--tier", help="Filter by security tier")
    lp.add_argument("--format", dest="fmt", default="table", choices=["table", "json"])
    sub.add_parser("show", help="Show credential details").add_argument("id")
    sub.add_parser("search", help="Search credentials").add_argument("query")
    sub.add_parser("audit", help="Audit credential index")
    rp = sub.add_parser("rotate", help="Guided credential rotation checklist")
    rp.add_argument("--credential")
    rp.add_argument("--all", dest="all_creds", action="store_true")
    rp.add_argument("--bootstrap", action="store_true")
    rp.add_argument("--format", dest="fmt", default="text", choices=["text", "json"])


def _add_broker_subparsers(sub) -> None:
    ap = sub.add_parser("add", help="Add a credential to the secrets repo")
    ap.add_argument("id")
    ap.add_argument("--var", dest="var_name")
    ap.add_argument("--value")
    ap.add_argument("--scope", choices=["global", "space", "project"])
    ap.add_argument("--space")
    ap.add_argument("--project")
    ap.add_argument("--tier", choices=["critical", "high", "medium", "low"])
    ap.add_argument("--category")
    ap.add_argument("--provider")
    ap.add_argument("--description")
    ap.add_argument("--existing", action="store_true")
    ap.add_argument("--overwrite", action="store_true")
    gp = sub.add_parser(
        "get", help="Serve a verified credential value (broker)",
        description="Serve a credential value on stdout. Every diagnostic goes to stderr.",
        epilog=GET_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    gp.add_argument("credential")
    gp.add_argument("--consumer", default="cli")
    gp.add_argument("--no-verify", action="store_true")
    gp.add_argument("--strict", action="store_true")
    sub.add_parser("adopt-token", help="Install a freshly minted token from stdin").add_argument(
        "--id", dest="adopt_id", default="claude-code-oauth"
    )
    sub.add_parser("compare", help="Fingerprint a credential on every declared host").add_argument("credential")
    sub.add_parser("doctor", help="Liveness for every credential (ok/FAIL/n-a)").add_argument(
        "--id", dest="doctor_id", default=None
    )
    sub.add_parser("sync", help="Sync credentials from central repo").add_argument("--instance")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Credential Manager — query and audit the credential index (DIP-0018)"
    )
    parser.add_argument("--data-dir", help="Datacore root directory")
    sub = parser.add_subparsers(dest="command", help="Available commands")
    _add_query_subparsers(sub)
    _add_broker_subparsers(sub)
    return parser


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return 1
    mgr = CredentialManager(data_dir=args.data_dir)
    dispatch = {
        "list": lambda: mgr.cmd_list(category=args.category, tier=args.tier, fmt=args.fmt),
        "show": lambda: mgr.cmd_show(args.id),
        "search": lambda: mgr.cmd_search(args.query),
        "audit": mgr.cmd_audit,
        "rotate": lambda: mgr.cmd_rotate(args.credential, args.all_creds, args.bootstrap, args.fmt),
        "add": lambda: mgr.cmd_add(
            args.id, args.var_name, args.value, args.scope, args.space, args.project,
            args.tier, args.category, args.provider, args.description, args.existing, args.overwrite,
        ),
        "get": lambda: mgr.cmd_get(args.credential, args.consumer, args.no_verify, args.strict),
        "adopt-token": lambda: mgr.cmd_adopt_token(args.adopt_id),
        "compare": lambda: mgr.cmd_compare(args.credential),
        "doctor": lambda: mgr.cmd_doctor(args.doctor_id),
        "sync": lambda: mgr.cmd_sync(instance=getattr(args, "instance", None)),
    }
    return dispatch.get(args.command, lambda: 1)()


if __name__ == "__main__":
    sys.exit(main() or 0)
