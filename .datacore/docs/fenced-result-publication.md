# Fenced Saved-Result Publication Contract (NS-11)

## Purpose

Defines the storage-boundary publication contract that prevents an expired worker
from overwriting saved task results after another worker takes over with a higher
monotonic fencing token (`algos.scheduler.LeaseTable`).

This contract is additive and preserves DIP-0034 indefinite `taskledger` holds:
ordinary task ledger claims remain indefinite and local-first without introducing
a central lease server or altering ledger replay semantics.

## Authority Scope

- Module: `.datacore/lib/result_publish.py`
- Pure lease & fencing core: `.datacore/lib/algos/scheduler.py` (`Lease`, `LeaseTable`)
- Persisted authority store (one per space, shared across OS processes via `fcntl.flock(LOCK_EX)`):
  - Git space: `<git-common-dir>/datacore-publication/leases.json` (shared across worktrees; never pollutes `git status`)
  - Non-git directory: `<space>/.datacore/state/publication/leases.json`
  - Optional override: `state_path` argument / `--state-path` CLI flag
- Default saved-result destination (when a task sets no `:RESULT_PATH:`):
  `<state_dir>/results/<safe_task_id>.md`
- Explicit destination: any canonical path inside `<space>` (excluding `ledger/` and `.git/`) or `<state_dir>/results/`. Path escapes via `..` or symlinks raise `ValueError`.

## Clock and Expiry Semantics

- Every authority call accepts `now: float | None = None`.
- When `now` is `None`, the authority checks `DATACORE_PUBLICATION_NOW` (finite float epoch seconds) before falling back to `time.time()`.
- A lease is valid strictly while `lease.expires_at > now` (matching `algos.scheduler.LeaseTable.validate_write`).
- Once `now >= lease.expires_at`, the old holder cannot publish and a replacement worker calling `acquire()` receives a strictly higher monotonic `fencing_token`.

## Python Interface

```python
from result_publish import LeaseAuthority, FencedPublishError

auth = LeaseAuthority(space)
lease = auth.acquire(task_id, holder=writer, ttl=300.0, now=1000.0)  # -> Lease | None
dest = auth.publish_bytes(task_id, destination, content, holder=lease.holder, fencing_token=lease.fencing_token, now=1050.0)
dest = auth.publish_text(task_id, destination, text, holder=lease.holder, fencing_token=lease.fencing_token, now=1050.0)
dest = auth.publish_file(task_id, source, destination, holder=lease.holder, fencing_token=lease.fencing_token, now=1050.0)
```

## CLI Interface (Cross-Process Workers)

```bash
python3 .datacore/lib/result_publish.py acquire --space <dir> --task <id> --holder <writer> --ttl <sec> [--now <epoch>]
python3 .datacore/lib/result_publish.py publish --space <dir> --task <id> --holder <writer> --fence <int> --dest <path> [--source <file>] [--now <epoch>]
python3 .datacore/lib/result_publish.py inspect --space <dir> --task <id>
```

- `acquire` exits `0` with `{"acquired": true, "lease": {...}}`, or `2` with `{"acquired": false}` if another unexpired holder owns the lease.
- `publish` exits `0` with `{"published": true, "path": "..."}`, or `2` with `{"published": false, "error": "..."}` on refusal.

## Final-Write Verification and Refusal Behavior

1. Payload bytes are staged and `fsync`ed to a private sibling temp file **before** acquiring the authority lock.
2. Under the exclusive authority lock (`fcntl.flock(LOCK_EX)`), the authority reloads `leases.json` from disk, resolves `now`, and runs `LeaseTable.validate_write(task_id, holder=holder, fencing_token=fencing_token, now=ts)`.
3. If validation fails (expired lease, stale fencing token, wrong holder, missing lease, or corrupt lease store):
   - The staged temp file is unlinked.
   - Any existing bytes at `destination` remain completely untouched.
   - `FencedPublishError` (subclass of `PermissionError`) is raised (CLI exits `2`).
4. Only when validation succeeds does `os.replace(staged, dest)` execute while still holding the exclusive authority lock.

## Live Runner Invocation (`taskrun.py`)

- In `taskrun.one()`, after `led.claim(tid)` and eligibility checks pass, `_claim_and_lease()` acquires a publication lease via `LeaseAuthority(space).acquire(tid, holder=writer, ttl=max(float(timeout), 60.0))`.
- The acquired `publication_lease` (`holder`, `fencing_token`, `expires_at`) is passed to `execute(task, plan_only, timeout)` and recorded on the run item (`out["fencing_token"]`).
- When execution finishes and the acceptance check passes, `_publish_result()` writes the saved result through `LeaseAuthority(space).publish_text(...)` to `prop(task, "result_path")` (if set) or `auth.default_result_path(tid)` **before** transitioning the task to `REVIEW`.
- If publication raises `FencedPublishError` (e.g., lease expired and a replacement worker took over during execution), the stored result bytes are left untouched, the task is NOT moved to `REVIEW`, and `taskrun.one()` returns `outcome="held"` with `why="publication lease fenced: ..."`.
