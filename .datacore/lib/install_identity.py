"""Declare who writes on this machine and in this installation (DIP-0044).

Used by server_setup.py: the machine's identity file and the entries of principals.yaml.
What is left of ledger_install.py; the rest installed the old ledger (deleted 2026-12-06).
"""
from __future__ import annotations

import os
import re
from pathlib import Path

#: The placeholder INSTALL.md writes into identity.env; not a declared person.
PLACEHOLDERS = {"your-name"}
_ACTOR = re.compile(r"[a-z0-9][a-z0-9_-]*")


class InstallRefused(Exception):
    """init/principals refused; the message says why and what to do."""


def _identity():
    import actor_identity
    return actor_identity


def registry_dir() -> Path:
    """Where principals.yaml is read from (the resolver's own answer)."""
    return _identity()._registry_dir()


def principals_path() -> Path:
    return registry_dir() / "principals.yaml"


def identity_file() -> Path:
    return Path(os.environ.get("DATACORE_IDENTITY_FILE",
                               str(Path.home() / ".datacore" / "identity.env")))


def validate_actor(actor: str) -> str:
    actor = (actor or "").strip()
    if not _ACTOR.fullmatch(actor) or actor in PLACEHOLDERS:
        raise InstallRefused(f"invalid writer name {actor!r}: use a person's name in lowercase letters, "
                             "digits, '-' or '_' (it becomes the log file <name>.jsonl)")
    return actor


# ---------------------------------------------------------------- identity

def declare_identity(actor: str) -> str:
    """Write DATACORE_ACTOR=<actor> to this machine's identity file.

    Never overwrites a declared identity: the same actor is a no-op, another
    one is refused. INSTALL.md's placeholder line is replaced.
    """
    env = (os.environ.get("DATACORE_ACTOR") or "").strip().lower()
    if env and env != actor:
        raise InstallRefused(f"this shell declares DATACORE_ACTOR={env}; this machine's identity is not "
                             f"{actor!r}. Unset it, or run init as {env}")
    path = identity_file()
    held = _identity()._parse_env_file(path).get("DATACORE_ACTOR", "").strip().lower()
    if held == actor:
        return f"identity: {path} already declares {actor}"
    if held and held not in PLACEHOLDERS:
        raise InstallRefused(f"this machine's identity is already declared as {held!r} in {path}; init "
                             f"never overwrites it. Each person runs init under their own login (their own "
                             f"HOME); to change this machine's writer, edit that file yourself")
    from file_utils import atomic_write_text
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
    kept = [l for l in lines if not re.match(r"\s*(export\s+)?DATACORE_ACTOR\s*=", l)]
    atomic_write_text(path, "\n".join(kept + [f"DATACORE_ACTOR={actor}"]) + "\n")
    return f"identity: declared {actor} in {path}"


# ---------------------------------------------------------------- principals

_HEADER = """\
# Principals: who writes to this installation's ledger (DIP-0044).
# Written by server_setup.py (install_identity.add_principal). Private to this
# installation: keep it out of any public repository.
#
# email_sha256 binds a git author email to a writer without writing the address
# down: the first 16 hex of sha256(lowercased email).
"""


def _entry(actor: str, kind: str, email_hash: str | None) -> str:
    emails = f"[{email_hash}]" if email_hash else "[]"
    return (f"  {actor}:\n"
            f"    kind: {kind}\n"
            f"    display: {actor}\n"
            f"    email_sha256: {emails}\n"
            f"    hosts: []\n"
            f"    writes_as: [{actor}]\n"
            f"    permission_mode: {'human' if kind == 'human' else 'propose'}\n")


def add_principal(actor: str, *, kind: str = "human", email: str | None = None) -> str:
    """Declare `actor` in principals.yaml, creating the file if there is none.

    Text is inserted, never re-dumped, so an existing file keeps its comments
    and layout; the result is re-read through the resolver and the old text
    restored if it does not validate.
    """
    actor = validate_actor(actor)
    if kind not in ("human", "agent"):
        raise InstallRefused(f"unknown principal kind {kind!r}: human or agent")
    ai = _identity()
    hashed = ai.email_hash(email) if email else None
    path = principals_path()
    from file_utils import atomic_write_text
    old = path.read_text(encoding="utf-8") if path.exists() else None
    current = ai.principals(path) if old is not None else {}
    owner = next((n for n, e in current.items()
                  if n == actor or actor in (e.get("writes_as") or [])), None)
    if owner is not None:
        have = list(current[owner].get("email_sha256") or [])
        if not hashed or hashed in have:
            return f"principals: {actor} is already declared ({path})"
        block = re.search(rf"(?m)^  {re.escape(owner)}:\n((?:    .*\n|\s*\n)*)", old)
        line = block and re.search(r"(?m)^    email_sha256:\s*\[([^\]\n]*)\]\s*$", block.group(1))
        if not line:
            raise InstallRefused(f"{owner} in {path} has no one-line email_sha256 list to extend; add "
                                 f"{hashed} to it by hand")
        start = block.start(1) + line.start()
        end = block.start(1) + line.end()
        items = [x.strip() for x in line.group(1).split(",") if x.strip()] + [hashed]
        new = old[:start] + f"    email_sha256: [{', '.join(items)}]" + old[end:]
        msg = f"principals: bound a new author email to {owner} ({path})"
    elif old is None:
        new = _HEADER + "version: 1\nprincipals:\n" + _entry(actor, kind, hashed)
        msg = f"principals: created {path} with {actor} ({kind})"
    else:
        m = re.search(r"(?m)^principals:[ \t]*\n", old)
        if not m:
            raise InstallRefused(f"{path} has no top-level 'principals:' block to add {actor} to")
        new = old[:m.end()] + _entry(actor, kind, hashed) + old[m.end():]
        msg = f"principals: added {actor} ({kind}) to {path}"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, new)
    try:
        if actor not in {n for n, e in ai.principals(path).items()} | {
                w for e in ai.principals(path).values() for w in (e.get("writes_as") or [])}:
            raise ValueError("not declared after the write")
    except ValueError as exc:
        if old is None:
            path.unlink()
        else:
            atomic_write_text(path, old)
        raise InstallRefused(f"{path} would not validate after adding {actor} ({exc}); left unchanged") from None
    return msg
