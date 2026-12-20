"""Credential index queries, audit, rotation, add/overwrite, and sync operations."""

from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Callable, Optional

import yaml

from .models import (
    PROVIDER_PATTERNS,
    ROTATION_DAYS,
    AuditIssue,
    AuditResult,
    Credential,
    CredentialIndex,
    RotationEntry,
    RotationIndex,
)

VALID_TIERS = {"critical", "high", "medium", "low"}
VALID_STATUSES = {"active", "missing", "revoked", "expired", "deprecated", "planned"}
STORE_PATTERNS = (
    "global.env", "credential-index.yaml", "spaces/*.env",
    "projects/*.env", "projects/*/*.env", "instances/*.yaml",
)
_NON_SECRET_VARS = frozenset({
    "DO_DROPLET_ID", "DO_DROPLET_IP", "DO_SSH_KEY_ID",
    "POSTHOG_PROJECT_ID", "ENGAGEMENT_CHAT_ID",
    "DATA_ESCROW_ADDRESS_SEPOLIA", "MIDJOURNEY_CHANNEL_ID",
})


def cred_to_dict(c: Credential) -> dict:
    d = {
        "id": c.id, "name": c.name, "type": c.type,
        "security_tier": c.security_tier, "category": c.category,
        "provider": c.provider, "status": c.status, "description": c.description,
        "locations": [
            {"path": loc.path, "var_name": loc.var_name, "primary": loc.primary, "note": loc.note}
            for loc in c.locations
        ],
        "used_by": c.used_by,
    }
    if c.documentation:
        d["documentation"] = c.documentation
    if c.note:
        d["note"] = c.note
    if c.extra:
        d.update(c.extra)
    return d


def run_list(index: CredentialIndex, category: str = None, tier: str = None, fmt: str = "table") -> int:
    creds = index.filter(category=category, tier=tier)
    if not creds:
        print("No credentials match the filter.")
        return 0
    if fmt == "json":
        print(json.dumps([cred_to_dict(c) for c in creds], indent=2))
        return 0
    print(f"{'ID':<30} {'Tier':<10} {'Category':<20} {'Provider':<15}\n" + "-" * 78)
    for c in creds:
        print(f"{c.id:<30} {c.security_tier:<10} {c.category:<20} {c.provider:<15}")
    print(f"\n{len(creds)} credential(s)")
    return 0


def run_show(index: CredentialIndex, cred_id: str) -> int:
    cred = index.get(cred_id)
    if cred is None:
        print(f"Credential '{cred_id}' not found.")
        suggestions = index.did_you_mean(cred_id)
        if suggestions:
            print(f"Did you mean: {', '.join(suggestions)}?")
        return 1
    for label, val in [
        ("ID", cred.id), ("Name", cred.name), ("Type", cred.type),
        ("Security Tier", cred.security_tier), ("Category", cred.category),
        ("Provider", cred.provider), ("Status", cred.status),
    ]:
        print(f"{label + ':':<15}{val}")
    for label, val in [("Description", cred.description), ("Docs", cred.documentation), ("Note", cred.note)]:
        if val:
            print(f"{label + ':':<15}{val}")
    _print_show_details(cred)
    return 0


def _print_show_details(cred: Credential) -> None:
    if cred.locations:
        print("\nLocations:")
        for loc in cred.locations:
            primary = " (primary)" if loc.primary else ""
            print(f"  {loc.path}: ${loc.var_name}{primary}")
            if loc.note:
                print(f"    Note: {loc.note}")
    if cred.used_by:
        print("\nUsed by:")
        for project in cred.used_by:
            print(f"  - {project}")
    if cred.extra:
        print("\nAdditional fields:")
        for k, v in cred.extra.items():
            print(f"  {k}: {v}")


def run_search(index: CredentialIndex, query: str) -> int:
    results = index.search(query)
    if not results:
        print(f"No credentials matching '{query}'.")
        return 0
    print(f"{'ID':<30} {'Name':<35} {'Tier':<10}\n" + "-" * 75)
    for c in results:
        name = c.name[:33] + ".." if len(c.name) > 35 else c.name
        print(f"{c.id:<30} {name:<35} {c.security_tier:<10}")
    print(f"\n{len(results)} result(s)")
    return 0


def _audit_credential(cred: Credential, data_dir: Path, issues: list[AuditIssue]) -> None:
    if cred.status not in VALID_STATUSES:
        issues.append(AuditIssue(
            "error", cred.id, f"Invalid status '{cred.status}' (valid: {', '.join(sorted(VALID_STATUSES))})"
        ))
    if cred.security_tier not in VALID_TIERS:
        issues.append(AuditIssue(
            "error", cred.id,
            f"Invalid security tier '{cred.security_tier}' (valid: {', '.join(sorted(VALID_TIERS))})",
        ))
    for loc in cred.locations:
        if loc.primary and not loc.path.startswith("secrets-repo://") and not (data_dir / loc.path).exists():
            issues.append(AuditIssue("warning", cred.id, f"Primary location file missing: {loc.path}"))
    has_loc = bool(cred.locations) or any(cred.extra.get(k) for k in ("var_name", "vars", "file_path"))
    if not has_loc:
        issues.append(AuditIssue("error", cred.id, "No storage locations or var_name defined"))


def run_audit(index: CredentialIndex, data_dir: Path) -> int:
    result = AuditResult(total_credentials=len(index.credentials))
    seen_ids: dict[str, int] = {}
    for i, cred in enumerate(index.credentials):
        result.checked += 1
        _audit_credential(cred, data_dir, result.issues)
        if cred.id in seen_ids:
            result.issues.append(AuditIssue("error", cred.id, f"Duplicate credential ID (first at index {seen_ids[cred.id]})"))
        seen_ids[cred.id] = i

    print(f"Credential Audit — {result.total_credentials} credential(s) checked\n" + "=" * 60)
    if not result.issues:
        print("All checks passed.")
        return 0
    order = {"error": 0, "warning": 1, "info": 2}
    icons = {"error": "E", "warning": "W", "info": "I"}
    for issue in sorted(result.issues, key=lambda x: (order[x.severity], x.credential_id)):
        print(f"[{icons[issue.severity]}] {issue.credential_id}: {issue.message}")
    infos = len([i for i in result.issues if i.severity == "info"])
    print(f"\nSummary: {len(result.errors)} error(s), {len(result.warnings)} warning(s), {infos} info")
    return 1 if result.errors else 0


def detect_provider(var_name: str) -> tuple[str, str]:
    for prefix, (name, url) in PROVIDER_PATTERNS.items():
        if var_name.startswith(prefix):
            return name, url
    if "_PRIVATE_KEY" in var_name or "_SECRET" in var_name:
        return "self-managed", ""
    return "unknown", ""


def bootstrap_rotation(rotation: RotationIndex, env_path: Path) -> int:
    count = 0
    with open(env_path) as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            match = re.match(r"^([A-Z_][A-Z0-9_]*)=", s)
            if not match:
                continue
            var_name = match.group(1)
            if var_name in _NON_SECRET_VARS or rotation.get(var_name):
                continue
            provider, url = detect_provider(var_name)
            rotation.upsert(RotationEntry(provider=provider, provider_url=url, env_var=var_name, status="active"))
            count += 1
    return count


def rotation_age(entry: RotationEntry) -> Optional[int]:
    if not entry.rotated_at:
        return None
    try:
        rotated = datetime.fromisoformat(entry.rotated_at.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - rotated).days
    except (ValueError, AttributeError):
        return None


def print_rotation_summary(rotation: RotationIndex) -> None:
    print(f"\n{'Env Var':<40} {'Last Rotated':<22} {'Next Due':<12}\n" + "-" * 74)
    for e in rotation.entries:
        print(f"{e.env_var:<40} {(e.rotated_at[:10] if e.rotated_at else 'never'):<22} {e.next_rotation or 'unknown':<12}")
    print(f"\n{len(rotation.entries)} credential(s) tracked")


def _select_rotation_entries(rotation: RotationIndex, credential: str | None, all_creds: bool):
    if credential:
        matches = [
            e for e in rotation.entries
            if credential.lower() in e.env_var.lower() or credential.lower() in e.credential.lower()
        ]
        if not matches:
            print(f"No credential matching '{credential}'.")
            return None, 1
        return matches, None
    if all_creds:
        return rotation.entries, None
    stale = rotation.stale()
    if not stale:
        print("All credentials are within rotation window. Nothing to rotate.")
        print_rotation_summary(rotation)
        return None, 0
    return stale, None


def _prompt_rotation_updates(entries: list[RotationEntry], rotation: RotationIndex, rotation_path: Path) -> int:
    print("Credential Rotation Checklist\n" + "=" * 58 + f"\n{len(entries)} credential(s) to review:\n")
    for i, entry in enumerate(entries, 1):
        age = rotation_age(entry)
        flag = " ** OVERDUE" if age and age > ROTATION_DAYS else ""
        print(
            f"  {i}. {entry.env_var}\n     Provider:  {entry.provider} ({entry.provider_url})\n"
            f"     Status:    {entry.status}\n     Last rot:  {entry.rotated_at or 'never'}{flag}\n"
            f"     Next due:  {entry.next_rotation or 'unknown'}\n"
        )
    print(
        "Rotation steps for each credential:\n  1. Visit the provider URL above\n"
        "  2. Generate a new key/token\n  3. Update the value in .datacore/env/.env\n"
        "  4. Deploy updated env to any servers\n  5. Confirm rotation below\n"
    )
    try:
        answer = input("Enter credential numbers to mark as rotated (comma-separated, or 'q' to quit): ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.")
        return 0
    if answer.lower() in ("q", "quit", ""):
        print("No changes made.")
        return 0
    _apply_rotation_marks(answer, entries, rotation, rotation_path)
    return 0


def _apply_rotation_marks(answer: str, entries: list[RotationEntry], rotation: RotationIndex, rotation_path: Path) -> None:
    now = datetime.now(timezone.utc)
    rotated_count = 0
    for part in (p.strip() for p in answer.split(",")):
        if not part.isdigit():
            continue
        idx = int(part) - 1
        if 0 <= idx < len(entries):
            entry = entries[idx]
            entry.rotated_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            entry.rotated_by = "manual"
            entry.next_rotation = (now + timedelta(days=ROTATION_DAYS)).strftime("%Y-%m-%d")
            entry.status = "active"
            rotation.upsert(entry)
            rotated_count += 1
            print(f"  Marked '{entry.env_var}' as rotated.")
    if rotated_count:
        rotation.save()
        print(f"\nUpdated {rotated_count} credential(s) in {rotation_path}")
    else:
        print("No credentials were marked as rotated.")


def _maybe_bootstrap_rotation(rotation: RotationIndex, env_path: Path, bootstrap: bool) -> int | None:
    if not bootstrap and (rotation.entries or not env_path.exists()):
        return None
    if not env_path.exists():
        print(f"No .env file found at {env_path}")
        return 1
    count = bootstrap_rotation(rotation, env_path)
    print(f"Bootstrapped {count} credential(s) from {env_path}")
    rotation.save()
    return 0 if bootstrap else None


def run_rotate(
    data_dir: Path, credential: str = None, all_creds: bool = False,
    bootstrap: bool = False, fmt: str = "text",
) -> int:
    rotation_path = data_dir / ".datacore" / "state" / "credential-index.yaml"
    rotation = RotationIndex(rotation_path)
    env_path = data_dir / ".datacore" / "env" / ".env"
    boot_rc = _maybe_bootstrap_rotation(rotation, env_path, bootstrap)
    if boot_rc is not None:
        return boot_rc
    if not rotation.entries:
        print(f"No credentials in rotation index.\nRun with --bootstrap to scan {env_path}")
        return 1
    entries, early_rc = _select_rotation_entries(rotation, credential, all_creds)
    if early_rc is not None:
        return early_rc
    if fmt == "json":
        output = {
            "total": len(rotation.entries),
            "credentials": [
                {
                    "env_var": e.env_var, "provider": e.provider, "provider_url": e.provider_url,
                    "status": e.status, "rotated_at": e.rotated_at, "next_due": e.next_rotation or "unknown",
                }
                for e in entries
            ],
        }
        print(json.dumps(output, indent=2))
        return 0
    return _prompt_rotation_updates(entries, rotation, rotation_path)


def git_secrets(secrets_dir: Path, *args, timeout: int = 30):
    return subprocess.run(
        ["git", "-C", str(secrets_dir), *args],
        capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
    )


def instance_label(secrets_dir: Path) -> str:
    f = secrets_dir / ".instance"
    return f.read_text().strip() if f.exists() else "this host"


def _changed_store_paths(secrets_dir: Path) -> list[str]:
    st = git_secrets(secrets_dir, "status", "--porcelain", "--untracked-files=all")
    if st.returncode != 0:
        return []
    raw_paths = sorted({line[3:].split(" -> ")[-1].strip('"') for line in st.stdout.splitlines()})
    return [
        p for p in raw_paths
        if any(fnmatch(p, pat) and p.count("/") == pat.count("/") for pat in STORE_PATTERNS)
    ]


def commit_store_edits(secrets_dir: Path) -> list[str]:
    paths = _changed_store_paths(secrets_dir)
    if not paths:
        return []
    msg = f"sync: store edits from {instance_label(secrets_dir)}\n\n" + "\n".join(f"- {p}" for p in paths)
    add = git_secrets(secrets_dir, "add", "--", *paths)
    commit = git_secrets(secrets_dir, "commit", "--only", "-m", msg, "--", *paths)
    if add.returncode or commit.returncode:
        print("WARNING: could not commit store edits; they stay local and reach no other host: " + ", ".join(paths), file=sys.stderr)
        return []
    print(f"Committed store edits: {', '.join(paths)}")
    return paths


def push_store(secrets_dir: Path) -> int:
    ahead = git_secrets(secrets_dir, "rev-list", "--count", "origin/main..HEAD")
    if ahead.returncode != 0 or ahead.stdout.strip() in ("", "0"):
        return 0
    push = git_secrets(secrets_dir, "push", "--quiet", "origin", "HEAD:main")
    if push.returncode != 0:
        print(
            f"ERROR: secrets push FAILED — {ahead.stdout.strip()} commit(s) stay on this host "
            "and other hosts keep the old values. Resolve and rerun 'creds sync'.",
            file=sys.stderr,
        )
        for line in push.stderr.splitlines()[-3:]:
            print(f"  git: {line}", file=sys.stderr)
        return 1
    print(f"Pushed {ahead.stdout.strip()} commit(s) to the secrets central repo")
    return 0


def run_sync(data_dir: Path, instance: str = None) -> int:
    secrets_dir = data_dir / ".datacore" / "secrets"
    sync_script = secrets_dir / "scripts" / "sync.sh"
    if not secrets_dir.exists():
        remote = os.environ.get("DATACORE_SECRETS_REMOTE") or "<your-secrets-remote>"
        print(f"Secrets repo not found at .datacore/secrets/\nBootstrap with: git clone {remote} .datacore/secrets")
        return 1
    if not sync_script.exists():
        print("sync.sh not found. Is the secrets repo properly initialized?")
        return 1
    commit_store_edits(secrets_dir)
    cmd = [str(sync_script)] + ([instance] if instance else [])
    result = subprocess.run(cmd, cwd=str(secrets_dir))
    if result.returncode != 0:
        print(
            f"creds sync: scripts/sync.sh failed (exit {result.returncode}); this host's env was "
            "not reassembled, so new values are not served and old ones may be stale. "
            f"Check the secrets repo: git -C {secrets_dir} status",
            file=sys.stderr,
        )
        return result.returncode
    return push_store(secrets_dir)


def sync_after_write(data_dir: Path, sync_fn: Callable[[], int]) -> int:
    secrets_dir = data_dir / ".datacore" / "secrets"
    if not (secrets_dir / "scripts" / "sync.sh").exists():
        print("\nNext: run 'creds sync' to assemble, then push to the secrets host")
        return 0
    if sync_fn() != 0:
        print(
            "Credential committed, but 'creds sync' failed, so 'creds get' does not "
            "serve it yet. Fix the sync and run 'creds sync'.",
            file=sys.stderr,
        )
        return 1
    print("Synced: 'creds get' serves it on this host. Other hosts: distribute.sh")
    return 0


def _prompt_space(secrets_dir: Path) -> str | None:
    spaces = sorted(f.stem for f in (secrets_dir / "spaces").glob("*.env"))
    print("\nAvailable spaces:\n" + "\n".join(f"  {i}. {s}" for i, s in enumerate(spaces, 1)))
    try:
        return spaces[int(input("Select space number: ").strip()) - 1]
    except (ValueError, IndexError):
        print("Invalid selection.")
        return None


def _prompt_scope(secrets_dir: Path, scope: str | None, space: str | None, project: str | None):
    if not scope:
        print(
            "\nScope:\n"
            "  1. global  — all instances get this\n"
            "  2. space   — only instances working in a specific space\n"
            "  3. project — project-specific credential"
        )
        scope = {"1": "global", "2": "space", "3": "project"}.get(input("Select scope (1/2/3): ").strip())
        if not scope:
            print("Invalid scope.")
            return None, None, None
    if scope == "space" and not space:
        space = _prompt_space(secrets_dir)
        if space is None:
            return None, None, None
    if scope == "project" and not project:
        project = input("Project path (e.g. 1-myteam/myproject): ").strip()
        if not project:
            print("Project path is required.")
            return None, None, None
    return scope, space, project


def _scope_env_file(secrets_dir: Path, scope: str, space: str | None, project: str | None) -> Path | None:
    return {
        "global": secrets_dir / "global.env",
        "space": secrets_dir / "spaces" / f"{space}.env",
        "project": secrets_dir / "projects" / f"{project}.env",
    }.get(scope)


def _prompt_var_and_value(var_name: str | None, value: str | None, existing: bool):
    if not var_name:
        var_name = input("Environment variable name (e.g. MY_API_KEY): ").strip()
        if not var_name:
            print("Variable name is required.")
            return None, None
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var_name):
        print(
            f"Refusing: --var must be an environment variable name ([A-Za-z_][A-Za-z0-9_]*), "
            f"got {len(var_name)} characters that do not look like one.\n"
            "Did you pass the secret to --var instead of --value?"
        )
        return None, None
    if existing:
        if value:
            print("Refusing: --existing indexes a value already in the store; do not pass --value.")
            return None, None
        return var_name, None
    if not value:
        value = getpass.getpass(f"Value for {var_name}: ")
        if not value:
            print("Value is required.")
            return None, None
    return var_name, value


def run_add(
    data_dir: Path, sync_fn: Callable[[], int], cred_id: str,
    var_name: str = None, value: str = None, scope: str = None, space: str = None,
    project: str = None, tier: str = None, category: str = None, provider: str = None,
    description: str = None, existing: bool = False, overwrite: bool = False,
) -> int:
    secrets_dir = data_dir / ".datacore" / "secrets"
    if not secrets_dir.exists():
        print("Secrets repo not found at .datacore/secrets/")
        return 1
    if overwrite:
        if existing:
            print("Refusing: --overwrite writes a new value; --existing writes none.")
            return 1
        return run_overwrite(data_dir, sync_fn, secrets_dir, cred_id, value, var_name)
    var_name, value = _prompt_var_and_value(var_name, value, existing)
    if var_name is None:
        return 1
    scope, space, project = _prompt_scope(secrets_dir, scope, space, project)
    if scope is None:
        return 1
    env_file = _scope_env_file(secrets_dir, scope, space, project)
    if env_file is None or not env_file.exists():
        print(f"Target file does not exist: {env_file}" if env_file else f"Unknown scope: {scope}")
        return 1
    entry = _build_add_entry(cred_id, var_name, scope, space, project, tier, category, provider, description)
    return _commit_added_credential(data_dir, sync_fn, secrets_dir, env_file, entry, value, existing)


def _prompt_default(value: str | None, prompt: str, default: str) -> str:
    if value:
        return value
    return input(prompt).strip() or default


def _build_add_entry(cred_id, var_name, scope, space, project, tier, category, provider, description) -> dict:
    tier = _prompt_default(tier, "Security tier (critical/high/medium/low) [medium]: ", "medium")
    category = _prompt_default(category, "Category (e.g. ai-services, trading, social): ", "general")
    provider = _prompt_default(provider, "Provider (e.g. anthropic, gateio): ", "unknown")
    desc = description if description is not None else (input("Description: ").strip() or "")
    entry = {
        "id": cred_id, "name": desc or cred_id, "type": "api_key",
        "tier": tier, "scope": scope, "category": category,
        "provider": provider, "var_name": var_name, "description": desc,
    }
    if scope == "space":
        entry["space"] = space
    if scope == "project":
        entry["project"] = project
    return entry


def _commit_added_credential(
    data_dir: Path, sync_fn: Callable[[], int], secrets_dir: Path,
    env_file: Path, entry: dict, value: str | None, existing: bool,
) -> int:
    from credential_store import add_credential
    try:
        env_file, index_file = add_credential(secrets_dir, env_file, entry, None if existing else value)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"Credential addition refused ({type(exc).__name__}); existing data preserved.", file=sys.stderr)
        return 1
    rel = env_file.relative_to(secrets_dir)
    if existing:
        print(f"Indexed {entry['var_name']} from {rel}; the store is unchanged")
    else:
        print(f"Added {entry['var_name']} to {rel} and the canonical index")
    files = [str(p.relative_to(secrets_dir.resolve())) for p in (env_file, index_file)]
    try:
        subprocess.run(["git", "add", "--", *files], cwd=str(secrets_dir), capture_output=True, check=True)
        subprocess.run(
            ["git", "commit", "--only", "-m", f"feat: add credential {entry['id']}", "--", *files],
            cwd=str(secrets_dir), capture_output=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        print("Credential stored durably, but Git commit failed; review the retained changes before retrying.", file=sys.stderr)
        return 1
    print("Committed the credential store and index to the secrets repo")
    return sync_after_write(data_dir, sync_fn)


def _pick_overwrite_var(cred_id: str, row: dict, var_name: str | None) -> str | None:
    declared = [row["var_name"]] if row.get("var_name") else [v for v in (row.get("vars") or []) if v]
    if var_name and var_name not in declared:
        print(f"Refusing: {cred_id} holds {', '.join(declared) or 'no variable'}, not {var_name}.", file=sys.stderr)
        return None
    if var_name:
        return var_name
    if len(declared) != 1:
        print(
            f"Refusing: {cred_id} holds {len(declared)} variables ({', '.join(declared)}); "
            "name the one to replace with --var.",
            file=sys.stderr,
        )
        return None
    return declared[0]


def _find_overwrite_target(secrets_dir: Path, cred_id: str, var_name: str | None) -> tuple[Path, str] | None:
    index = yaml.safe_load((secrets_dir / "credential-index.yaml").read_text()) or {}
    row = next((r for r in index.get("credentials") or [] if isinstance(r, dict) and r.get("id") == cred_id), None)
    if not row:
        print(f"Refusing: {cred_id} is not indexed; add it without --overwrite.", file=sys.stderr)
        return None
    env_file = _scope_env_file(secrets_dir, row.get("scope"), row.get("space"), row.get("project"))
    if env_file is None or not env_file.exists():
        print(f"Refusing: {cred_id} has no store file for scope {row.get('scope')!r}.", file=sys.stderr)
        return None
    chosen = _pick_overwrite_var(cred_id, row, var_name)
    return (env_file, chosen) if chosen is not None else None


def run_overwrite(
    data_dir: Path, sync_fn: Callable[[], int], secrets_dir: Path,
    cred_id: str, value: str = None, var_name: str = None,
) -> int:
    from credential_store import overwrite_credential
    target = _find_overwrite_target(secrets_dir, cred_id, var_name)
    if target is None:
        return 1
    env_file, chosen = target
    val = value or getpass.getpass(f"New value for {chosen}: ")
    try:
        overwrite_credential(secrets_dir, env_file, chosen, val)
    except (OSError, ValueError) as exc:
        print(f"Overwrite refused ({exc}); existing data preserved.", file=sys.stderr)
        return 1
    rel = str(env_file.resolve().relative_to(secrets_dir.resolve()))
    print(f"Replaced {chosen} in {rel}")
    try:
        subprocess.run(
            ["git", "commit", "--only", "-m", f"chore: overwrite credential {cred_id}", "--", rel],
            cwd=str(secrets_dir), capture_output=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        print("Value stored, but Git commit failed; review the retained change before retrying.", file=sys.stderr)
        return 1
    print("Committed the credential store to the secrets repo")
    return sync_after_write(data_dir, sync_fn)
