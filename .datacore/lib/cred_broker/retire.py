"""Credential retirement (OPS-7) and systemd EnvironmentFile consumer detection."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from .env_stores import _env_keys, _line_key, expand_patterns

SYSTEMD_UNIT_DIRS = {
    "user": ("{HOME}/.config/systemd/user",),
    "system": ("/etc/systemd/system",),
}


def _prune_file(path: Path, retired: set) -> list[str]:
    """Drop every assignment of a retired variable atomically, preserving file mode."""
    lines = path.read_text().splitlines(keepends=True)
    keep, removed = [], []
    for line in lines:
        k = _line_key(line)
        if k in retired:
            removed.append(k)
        else:
            keep.append(line)
    if not removed:
        return []
    mode = path.stat().st_mode & 0o777
    tmp = path.with_name(f".{path.name}.retire-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write("".join(keep))
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return sorted(set(removed))


def _is_oneshot(unit: Path, text: str) -> bool:
    """True when the unit or its drop-ins declare Type=oneshot (last wins)."""
    kind = None
    texts = [text]
    for conf in sorted(unit.parent.glob(f"{unit.name}.d/*.conf")):
        try:
            texts.append(conf.read_text())
        except OSError:
            continue
    for t in texts:
        for ln in t.splitlines():
            ln = ln.replace(" ", "").strip()
            if ln.startswith("Type="):
                kind = ln.partition("=")[2]
    return kind == "oneshot"


def _unit_refs_targets(text: str, targets: set[str], home: str) -> bool:
    refs: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("EnvironmentFile="):
            refs.extend(s.partition("=")[2].split())
    return any(
        os.path.realpath(os.path.expanduser(r.lstrip("-").replace("%h", home))) in targets
        for r in refs
    )


def _scan_unit_dir(
    scope: str, d: Path, targets: set[str], home: str,
    restart: set[tuple[str, str]], deferred: set[tuple[str, str]],
) -> None:
    for unit in sorted(Path(d).glob("*.service")):
        try:
            text = unit.read_text()
        except OSError:
            continue
        if not _unit_refs_targets(text, targets, home):
            continue
        if _is_oneshot(unit, text):
            deferred.add((scope, unit.name))
            continue
        name = unit.name[:-len("@.service")] + "@*.service" if unit.name.endswith("@.service") else unit.name
        restart.add((scope, name))


def env_consumers_split(
    changed,
    unit_dirs: dict | None = None,
    default_dirs: dict | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Return (restart, deferred) systemd units referencing any path in ``changed``."""
    home = str(Path.home())
    targets = {os.path.realpath(str(p)) for p in changed}
    if unit_dirs is None:
        base = default_dirs if default_dirs is not None else SYSTEMD_UNIT_DIRS
        unit_dirs = {s: [Path(d.format(HOME=home)) for d in ds] for s, ds in base.items()}
    restart: set[tuple[str, str]] = set()
    deferred: set[tuple[str, str]] = set()
    for scope, dirs in unit_dirs.items():
        for d in dirs:
            _scan_unit_dir(scope, d, targets, home, restart, deferred)
    return sorted(restart), sorted(deferred)


def _prune_stores(
    retired: list[str], assembled: Path, known_pats, data_dir: Path, attest_fn: Callable
) -> tuple[list, list]:
    pruned, unwritable = [], []
    skip = {os.path.realpath(str(assembled))}
    retired_set = set(retired)
    for path in sorted(expand_patterns(known_pats, data_dir)):
        if os.path.realpath(str(path)) in skip:
            continue
        try:
            removed = _prune_file(path, retired_set)
        except OSError:
            held = sorted({k for k in _env_keys(path) if k in retired_set})
            if held:
                unwritable.append((path, held))
            continue
        if removed:
            pruned.append((path, removed))
            attest_fn("credential.retire", ref=str(path), detail=f"{','.join(removed)} removed (names only)")
    return pruned, unwritable


def retire_absent(
    previous_keys,
    *,
    env_dir: Path,
    data_dir: Path,
    known_pats,
    attest_fn: Callable,
    env_replaced: bool = True,
    unit_dirs: dict | None = None,
    default_unit_dirs: dict | None = None,
) -> dict:
    """Remove retired variables from Datacore-owned stores and report consumer units."""
    assembled = env_dir / ".env"
    retired = sorted(set(previous_keys) - set(_env_keys(assembled)))
    pruned, unwritable = (
        _prune_stores(retired, assembled, known_pats, data_dir, attest_fn) if retired else ([], [])
    )
    changed = [p for p, _ in pruned] + ([assembled] if env_replaced else [])
    restart, deferred = (
        env_consumers_split(changed, unit_dirs, default_unit_dirs) if changed else ([], [])
    )
    return {
        "retired": retired, "pruned": pruned, "unwritable": unwritable,
        "consumers": restart, "deferred": deferred,
    }


def cmd_retire(previous_keys_file: str, env_replaced: bool, retire_fn: Callable) -> int:
    try:
        prev = set(Path(previous_keys_file).read_text().split())
    except OSError:
        prev = set()
    out = retire_fn(prev, env_replaced=env_replaced)
    if out["retired"]:
        print(f"  retired: {', '.join(out['retired'])}")
    for path, names in out["pruned"]:
        print(f"  removed {', '.join(names)} from {path}")
    for path, names in out["unwritable"]:
        print(f"  CANNOT REMOVE {', '.join(names)} from {path} (not writable; needs its owner)")
    for scope, unit in out["consumers"]:
        print(f"restart {scope} {unit}")
    for _scope, unit in out["deferred"]:
        print(f"  deferred: {unit} is a oneshot job; it reads the new env at its next start, never restarted mid-run")
    return 1 if out["unwritable"] else 0
