"""Delegation inbox routing, policy handoff enforcement, and canary/result verification (TSK-12, AGT-13, AGT-14)."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import taskledger as L


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _walk_up_file(space: Path, rel: str) -> Path | None:
    here = Path(space).resolve()
    for cand in (here, *here.parents):
        p = cand / rel
        if p.is_file():
            return p
        if cand != here and (cand / ".datacore").is_dir():
            break
    env_root = (os.environ.get("DATACORE_ROOT") or "").strip()
    if not env_root:
        return None
    root = Path(env_root).resolve()
    p = root / rel
    return p if p.is_file() and here.is_relative_to(root) else None


def _personal_inbox(root: Path) -> Path | None:
    try:
        import spaces
        personal = spaces.space_for("personal", root)
    except Exception:  # noqa: BLE001 -- no install.yaml or roles.personal
        return None
    if not personal:
        return None
    space_dir = Path(root) / personal
    return (space_dir / "org" / "inbox.org") if space_dir.is_dir() else None


def _inbox_entry(finding: dict) -> str:
    title = str(finding.get("title") or "Unassigned work").replace("\r", " ").replace("\n", " ").strip()
    space = str(finding.get("space") or "")
    tid = str(finding.get("id") or "")
    return (
        f"* TODO {title}\n"
        f":PROPERTIES:\n"
        f":ID: {tid}\n"
        f":SOURCE_SPACE: {space}\n"
        f":SOURCE_TASK_ID: {tid}\n"
        f":END:\n"
        f"Unassigned AI work in {space} (task {tid}): assign a person or agent.\n"
    )


def _pending_inbox_entries(unassigned: list[dict], filed: dict, existing: str) -> tuple[list[str], list[str]]:
    appended: list[str] = []
    chunks: list[str] = []
    existing_lines = set(existing.splitlines())
    for f in unassigned:
        key = f"{f['space']}/{f['id']}"
        tid = str(f.get("id") or "")
        title = str(f.get("title") or "")
        if key in filed or (tid and f":SOURCE_TASK_ID: {tid}" in existing_lines):
            filed[key] = title
            continue
        chunks.append(_inbox_entry(f))
        filed[key] = title
        appended.append(key)
    return appended, chunks


def _write_inbox_chunks(inbox: Path, existing: str, chunks: list[str]) -> None:
    if not chunks:
        return
    inbox.parent.mkdir(parents=True, exist_ok=True)
    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    tmp = inbox.with_name(f".{inbox.name}.{os.getpid()}.tmp")
    tmp.write_text(existing + prefix + "".join(chunks), encoding="utf-8")
    tmp.replace(inbox)


def file_unassigned_to_inbox(found: list[dict], *, root: Path, state_path: Path, dry_run: bool = False) -> list[str]:
    """File each unassigned AI task once into the owner's personal org/inbox.org (TSK-12)."""
    unassigned = [f for f in found if f.get("kind") == "no_assignee"]
    inbox = None if (not unassigned or dry_run) else _personal_inbox(root)
    if inbox is None:
        return []
    state = _load_json(state_path)
    prev_filed = state.get("filed_inbox") or {}
    filed = dict(prev_filed)
    existing = inbox.read_text(encoding="utf-8") if inbox.exists() else ""
    appended, chunks = _pending_inbox_entries(unassigned, filed, existing)
    _write_inbox_chunks(inbox, existing, chunks)
    if appended or len(filed) != len(prev_filed):
        _save_json(state_path, {**state, "filed_inbox": filed})
    return appended


def _canonical_actor(name: str) -> str:
    raw = (L.actor(str(name or "")) or "").strip().lower()
    try:
        import actor_identity
        canon = actor_identity.principal_of(raw)[0]
        return str(canon).strip().lower() if canon else raw
    except Exception:  # noqa: BLE001 -- fallback to raw actor name
        return raw


def _policy_allowed_targets(policy, acting: str) -> tuple[set[str], set[str]] | None:
    canon_sender = _canonical_actor(acting)
    entry = policy.principals.get(acting) or policy.principals.get(canon_sender)
    if not isinstance(entry, dict) or "may_delegate_to" not in entry:
        return None
    raw_list = entry.get("may_delegate_to") or []
    return ({str(a).strip().lower() for a in raw_list}, {_canonical_actor(a) for a in raw_list})


def delegation_policy_problem(space: Path, sender: str | None, assignee: str, agent_writer: str, is_person) -> str | None:
    """Enforce approvals_policy.yaml `principals.<sender>.may_delegate_to` when configured (AGT-13)."""
    acting = L.actor(sender) if sender else L.actor(agent_writer)
    if not acting or is_person(acting):
        return None
    policy_path = _walk_up_file(Path(space), ".datacore/config/approvals_policy.yaml")
    if policy_path is None:
        return None
    try:
        import approvals_policy
        policy = approvals_policy.load_policy(policy_path)
    except Exception as exc:  # noqa: BLE001 -- fail closed when an existing policy file cannot load
        return f"forbidden delegation: delegation policy unreadable ({exc})"
    limits = _policy_allowed_targets(policy, acting)
    if limits is None:
        return None
    raw_allowed, canon_allowed = limits
    if L.actor(assignee).strip().lower() not in raw_allowed and _canonical_actor(assignee) not in canon_allowed:
        return f"forbidden delegation: {acting} may not delegate to {assignee}"
    return None


def unknown_assignee_problem(assignee: str, people) -> str | None:
    """Refuse unknown delegation receivers when a roster is supplied (AGT-2)."""
    if not people:
        return None
    known = {str(p).lower() for p in people}
    if L.actor(assignee).lower() not in known:
        return f"nothing was filed: unknown assignee {assignee!r} is not in the roster"
    return None


def filing_gate_problem(space: Path, sender: str | None, assignee: str, agent_writer: str, is_person, people) -> str | None:
    """Combined unknown-receiver and delegation-policy check for delegation.file."""
    return unknown_assignee_problem(assignee, people) or delegation_policy_problem(space, sender, assignee, agent_writer, is_person)


def canary_check_passes(space: Path, task: dict) -> bool:
    """Independently re-run a canary task's check command before confirming DONE (AGT-14)."""
    cmd = str(task.get("check") or "").strip()
    if not cmd:
        return False
    try:
        res = subprocess.run(cmd, shell=True, cwd=str(space), capture_output=True, text=True, timeout=60)
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def confirm_canary_if_ready(space: Path, led, task: dict | None, writer: str, is_canary_fn=None) -> str:
    """Confirm a REVIEW canary DONE only when it is an intact canary completed by another actor and its check passes."""
    if not task:
        return "missing"
    state = task["state"]
    if is_canary_fn is not None and not is_canary_fn(task):
        return state
    if state == "REVIEW" and L.actor(task.get("worker")) not in (None, L.actor(writer)):
        if canary_check_passes(space, task):
            led.set(task["id"], state="DONE")
            return L.state_of(space)[0][task["id"]]["state"]
    return state


def _location_from_run(row: dict) -> str:
    if isinstance(row.get("result"), str) and row["result"].strip():
        return row["result"].strip()
    files = row.get("files")
    if isinstance(files, list) and files:
        return ", ".join(str(x) for x in files[:3])
    if isinstance(row.get("result_path"), str) and row["result_path"].strip():
        return row["result_path"].strip()
    return ""


def result_location(st, tid: str, task: dict, prop_fn) -> str:
    """Return the saved result location recorded by the latest run, or the task's SURFACE (AGT-14)."""
    for e in reversed(st.runs):
        data = e.get("data")
        rows = data.get("tasks") if isinstance(data, dict) else None
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("task") == tid:
                loc = _location_from_run(r)
                if loc:
                    return loc
    surface = prop_fn(task, "surface")
    return str(surface).strip() if surface else ""


def format_location_suffix(st, tid: str, task: dict, prop_fn) -> str:
    if task.get("state") not in ("DONE", "REVIEW"):
        return ""
    loc = result_location(st, tid, task, prop_fn)
    return f" ({loc})" if loc else ""
