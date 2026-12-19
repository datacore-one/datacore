#!/usr/bin/env python3
"""Lease-authorized, fencing-token-checked saved-result publication (NS-11).

Imperative shell over pure `algos.scheduler.LeaseTable`. Preserves DIP-0034
indefinite taskledger holds while binding saved-result storage publication
to a single space-scoped, file-locked lease authority shared across OS
processes.

Authority scope:
  - Git space: `<git-common-dir>/datacore-publication/leases.json`
    (shared across worktrees of the same repo; never dirties git status)
  - Non-git directory: `<space>/.datacore/state/publication/leases.json`
  - Override: `state_path` parameter or `--state-path` CLI option

Clock / expiry:
  - Explicit `now: float` parameter takes precedence
  - Else `DATACORE_PUBLICATION_NOW` environment variable (finite float epoch)
  - Else `time.time()`
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import secrets
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from algos.scheduler import Lease, LeaseTable
from algos.storage import LeaseStore, ResultPublisher

__all__ = [
    "DEFAULT_TTL",
    "ENV_NOW",
    "FencedPublishError",
    "Lease",
    "LeaseAuthority",
    "LeaseStore",
    "ResultPublisher",
    "default_state_dir",
]

ENV_NOW = "DATACORE_PUBLICATION_NOW"
DEFAULT_TTL = 3600.0


class FencedPublishError(PermissionError):
    """Raised when a stale, expired, or unowned worker attempts to publish."""

    def __init__(self, task_id: str, holder: str, fencing_token: int, reason: str) -> None:
        super().__init__(f"publication refused for {task_id} ({holder}, fence={fencing_token}): {reason}")
        self.task_id = task_id
        self.holder = holder
        self.fencing_token = fencing_token
        self.reason = reason


def _resolve_now(now: float | None) -> float:
    raw = os.environ.get(ENV_NOW, "").strip() if now is None else now
    ts = time.time() if raw == "" else float(raw)
    if isinstance(now, bool) or not math.isfinite(ts):
        raise ValueError(f"invalid timestamp: {now!r}")
    return ts


def _validate_ttl(ttl: float) -> float:
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
        raise ValueError(f"ttl must be a positive finite number: {ttl!r}")
    return float(ttl)


def _git_common_dir(space: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(space), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (res.stdout or "").strip()
    return Path(out).resolve() if res.returncode == 0 and out else None


def default_state_dir(space: str | Path) -> Path:
    root = Path(space).resolve()
    git_dir = _git_common_dir(root)
    if git_dir is not None:
        return git_dir / "datacore-publication"
    return root / ".datacore" / "state" / "publication"


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    data = json.dumps(payload, sort_keys=True, indent=2).encode("utf-8")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _is_finite_number(val: object) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def _is_pos_int(val: object) -> bool:
    return not isinstance(val, bool) and isinstance(val, int) and val >= 1


def _decode_lease(tid: str, item: object) -> Lease:
    if not isinstance(tid, str) or not isinstance(item, dict):
        raise ValueError("invalid lease entry")
    exp, tok = item.get("expires_at"), item.get("fencing_token")
    if not _is_finite_number(exp) or not _is_pos_int(tok):
        raise ValueError("invalid lease expiry or fencing_token")
    task_id, holder = item.get("task_id"), item.get("holder")
    if task_id != tid or not isinstance(holder, str) or not holder:
        raise ValueError("invalid lease identity")
    return Lease(task_id=task_id, holder=holder, expires_at=float(exp), fencing_token=int(tok))


def _decode_table(raw: dict) -> LeaseTable:
    epoch = raw.get("epoch")
    entries = raw.get("leases")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0 or not isinstance(entries, dict):
        raise ValueError("invalid lease authority payload")
    leases = {tid: _decode_lease(tid, item) for tid, item in entries.items()}
    return LeaseTable(_leases=leases, _epoch=epoch)


def _encode_table(table: LeaseTable) -> dict:
    return {
        "epoch": table._epoch,
        "leases": {tid: asdict(lease) for tid, lease in sorted(table._leases.items())},
    }


def _refusal_reason(table: LeaseTable, task_id: str, holder: str, fencing_token: int, ts: float) -> str:
    cur = table._leases.get(task_id)
    if cur is None:
        return "no active lease for task"
    if cur.expires_at <= ts:
        return f"lease expired at {cur.expires_at} (now={ts})"
    if cur.fencing_token != fencing_token:
        return f"stale fencing token {fencing_token} != current {cur.fencing_token}"
    if cur.holder != holder:
        return f"holder mismatch {holder!r} != current {cur.holder!r}"
    return "lease validation failed"


class LeaseAuthority:
    """Space-scoped, file-locked lease authority for fenced result publication.

    Implements both ``LeaseStore`` and ``ResultPublisher``. Passing an optional
    ``lease_store`` delegates lease acquisition and fence validation to an
    external store (e.g., PostgreSQL) while keeping atomic destination staging.
    """

    def __init__(
        self,
        space: str | Path,
        *,
        state_path: str | Path | None = None,
        lease_store: LeaseStore | None = None,
    ) -> None:
        self.space = Path(space).resolve()
        base_dir = default_state_dir(self.space)
        self.state_path = Path(state_path).resolve() if state_path else (base_dir / "leases.json")
        self.lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        self.results_dir = self.state_path.parent / "results"
        self._lease_store = lease_store

    def default_result_path(self, task_id: str) -> Path:
        safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in task_id)
        return self.results_dir / f"{safe_id}.md"

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _load_table(self) -> LeaseTable:
        if not self.state_path.exists():
            return LeaseTable()
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("lease store root must be an object")
        return _decode_table(raw)

    def _resolve_destination(self, destination: str | Path) -> Path:
        p = Path(destination)
        dest = (self.space / p if not p.is_absolute() else p).resolve()
        in_space = dest.is_relative_to(self.space) and dest != self.space
        in_results = dest.is_relative_to(self.results_dir.resolve())
        if not (in_space or in_results):
            raise ValueError(f"destination escapes publication boundary: {destination}")
        if not in_results and in_space and dest.relative_to(self.space).parts[0] in ("ledger", ".git"):
            raise ValueError(f"destination cannot target protected directory: {destination}")
        return dest

    def acquire(
        self, task_id: str, *, holder: str, ttl: float = DEFAULT_TTL, now: float | None = None
    ) -> Lease | None:
        if not task_id or not holder:
            raise ValueError("task_id and holder must be non-empty strings")
        ts = _resolve_now(now)
        dur = _validate_ttl(ttl)
        if self._lease_store is not None:
            return self._lease_store.acquire(task_id, holder=holder, ttl=dur, now=ts)
        with self._locked():
            table = self._load_table()
            lease = table.acquire(task_id, holder=holder, now=ts, ttl=dur)
            if lease is not None:
                _atomic_write_json(self.state_path, _encode_table(table))
            return lease

    def current(self, task_id: str) -> Lease | None:
        if self._lease_store is not None:
            return self._lease_store.current(task_id)
        with self._locked():
            return self._load_table()._leases.get(task_id)

    def validate(self, task_id: str, *, holder: str, fencing_token: int, now: float | None = None) -> bool:
        ts = _resolve_now(now)
        if self._lease_store is not None:
            try:
                return self._lease_store.validate(
                    task_id, holder=holder, fencing_token=fencing_token, now=ts
                ) is True
            except Exception:
                return False
        with self._locked():
            return self._load_table().validate_write(
                task_id, holder=holder, fencing_token=fencing_token, now=ts
            )

    def _stage_bytes(self, dest: Path, content: bytes) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        staged = dest.with_name(f".{dest.name}.{os.getpid()}.{secrets.token_hex(6)}.staged")
        with staged.open("wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        return staged

    def commit_fenced(
        self,
        task_id: str,
        *,
        holder: str,
        fencing_token: int,
        commit,
        now: float | None = None,
    ) -> bool:
        """Atomically validate lease authority and invoke ``commit()`` under the lease lock."""
        ts = _resolve_now(now)
        if self._lease_store is not None:
            try:
                return self._lease_store.commit_fenced(
                    task_id, holder=holder, fencing_token=fencing_token, commit=commit, now=ts
                ) is True
            except Exception:
                return False
        with self._locked():
            table = self._load_table()
            if not table.validate_write(task_id, holder=holder, fencing_token=fencing_token, now=ts):
                return False
            commit()
            return True

    def _commit_with_external_store(
        self,
        store: LeaseStore,
        staged: Path,
        dest: Path,
        task_id: str,
        holder: str,
        fencing_token: int,
        now: float | None,
    ) -> None:
        ts = _resolve_now(now)
        fn = getattr(store, "commit_fenced", None)
        if not callable(fn):
            raise FencedPublishError(
                task_id, holder, fencing_token, "external lease store lacks atomic commit_fenced"
            )
        committed = False

        def _do_replace() -> None:
            nonlocal committed
            os.replace(staged, dest)
            committed = True

        try:
            ok = fn(task_id, holder=holder, fencing_token=fencing_token, commit=_do_replace, now=ts)
        except FencedPublishError:
            raise
        except Exception as exc:
            raise FencedPublishError(task_id, holder, fencing_token, f"lease store error: {exc}") from exc
        if ok is not True or not committed:
            raise FencedPublishError(task_id, holder, fencing_token, "external lease validation failed")

    def _commit_local(
        self, staged: Path, dest: Path, task_id: str, holder: str, fencing_token: int, now: float | None
    ) -> None:
        with self._locked():
            ts = _resolve_now(now)
            try:
                table = self._load_table()
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                raise FencedPublishError(task_id, holder, fencing_token, f"corrupt lease store: {exc}") from exc
            if not table.validate_write(task_id, holder=holder, fencing_token=fencing_token, now=ts):
                reason = _refusal_reason(table, task_id, holder, fencing_token, ts)
                raise FencedPublishError(task_id, holder, fencing_token, reason)
            os.replace(staged, dest)

    def publish_bytes(
        self,
        task_id: str,
        destination: str | Path,
        content: bytes,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> Path:
        dest = self._resolve_destination(destination)
        staged = self._stage_bytes(dest, content)
        try:
            if self._lease_store is not None:
                self._commit_with_external_store(
                    self._lease_store, staged, dest, task_id, holder, fencing_token, now
                )
            else:
                self._commit_local(staged, dest, task_id, holder, fencing_token, now)
            return dest
        finally:
            if staged.exists():
                staged.unlink(missing_ok=True)

    def publish_text(
        self,
        task_id: str,
        destination: str | Path,
        text: str,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> Path:
        return self.publish_bytes(
            task_id, destination, text.encode("utf-8"),
            holder=holder, fencing_token=fencing_token, now=now,
        )

    def publish_file(
        self,
        task_id: str,
        source: str | Path,
        destination: str | Path,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> Path:
        return self.publish_bytes(
            task_id, destination, Path(source).read_bytes(),
            holder=holder, fencing_token=fencing_token, now=now,
        )


def _cmd_acquire(args: argparse.Namespace) -> int:
    auth = LeaseAuthority(args.space, state_path=args.state_path)
    lease = auth.acquire(args.task, holder=args.holder, ttl=args.ttl, now=args.now)
    if lease is None:
        print(json.dumps({"acquired": False}))
        return 2
    print(json.dumps({"acquired": True, "lease": asdict(lease)}))
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    auth = LeaseAuthority(args.space, state_path=args.state_path)
    content = Path(args.source).read_bytes() if args.source else sys.stdin.buffer.read()
    try:
        path = auth.publish_bytes(
            args.task, args.dest, content,
            holder=args.holder, fencing_token=args.fence, now=args.now,
        )
    except (FencedPublishError, ValueError) as exc:
        print(json.dumps({"published": False, "error": str(exc)}))
        return 2
    print(json.dumps({"published": True, "path": str(path)}))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    auth = LeaseAuthority(args.space, state_path=args.state_path)
    lease = auth.current(args.task)
    print(json.dumps({"lease": asdict(lease) if lease else None}))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="result_publish", description="Fenced saved-result publication CLI")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("acquire", "publish", "inspect"):
        sp = sub.add_parser(name)
        sp.add_argument("--space", required=True)
        sp.add_argument("--task", required=True)
        sp.add_argument("--state-path", default=None)
        if name in ("acquire", "publish"):
            sp.add_argument("--holder", required=True)
            sp.add_argument("--now", type=float, default=None)
        if name == "acquire":
            sp.add_argument("--ttl", type=float, default=DEFAULT_TTL)
        if name == "publish":
            sp.add_argument("--fence", type=int, required=True)
            sp.add_argument("--dest", required=True)
            sp.add_argument("--source", default=None)
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    handlers = {"acquire": _cmd_acquire, "publish": _cmd_publish, "inspect": _cmd_inspect}
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
