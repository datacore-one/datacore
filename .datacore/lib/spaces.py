"""Space discovery.

A directory is a space if it carries ``.datacore/config.yaml`` with a ``space:``
key — the way git finds ``.git`` and monorepo tools find ``package.json``.
Location stops mattering, so a space may live at the install root, nested under
another space, or anywhere else.

This replaces globbing ``[0-9]-*/`` at the install root, which was duplicated
across fifteen call sites and conflated three separate things: whether a
directory *is* a space, what *kind* of space it is, and its local sort order.
The numeric prefix is a per-install ordinal — the same space repo is ``5-x`` in
one install and ``9-x`` in another — so it never carried identity.

Migration is deliberately non-breaking. ``discover_spaces()`` returns the
**union** of marker-discovered and glob-discovered directories, so nothing that
was found before stops being found. ``discovery_discrepancy()`` reports where
the two disagree; once it is empty for every install, ``include_legacy`` can
default to False and the glob can go. See DIP-0015 and issue #41.

Typical use::

    from spaces import discover_spaces

    for space in discover_spaces():
        next_actions = space.path / "org" / "next_actions.org"

    for space in discover_spaces(types={"team"}):
        ...
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, replace
import re
from pathlib import Path
from urllib.parse import urlsplit

try:
    import yaml
    from yaml_safety import UniqueStringKeyLoader
except ImportError:  # the role lookup must still answer from a bare system python
    yaml = None     # (launchd, sudo); discovery itself needs PyYAML

log = logging.getLogger(__name__)

MARKER = Path(".datacore") / "config.yaml"

#: Legacy pattern. Retained so a space that has not yet gained a marker keeps
#: being discovered. Remove once discovery_discrepancy() is empty everywhere.
LEGACY_GLOB = "[0-9]*-*"

#: Directory name suffixes that match LEGACY_GLOB but are never spaces.
#: ``-archive`` dirs are archival stores; ``.git`` suffix indicates a bare repo.
#: These are excluded from legacy discovery to keep discovery_discrepancy()
#: focused on real unmarked spaces.
LEGACY_SKIP_SUFFIXES: frozenset[str] = frozenset({"-archive", ".git"})

#: A client space nested under its owner sits at e.g.
#: ``<root>/<space>/1-tracks/clients/<name>`` — depth 4 — so 4 is the shallowest
#: bound that works today and leaves no headroom. One extra grouping directory
#: would push a space out of discovery *silently*, which is the failure mode
#: this module exists to remove. 5 costs one more level of a walk that already
#: skips everything expensive.
MAX_DEPTH = 5

#: Never descended into. ``2-projects`` holds cloned repositories with their own
#: dependency trees and is the single biggest cost in an unbounded walk.
SKIP_DIRS = frozenset({
    # Installed code, fixtures, dependencies and private module state are not
    # data-space discovery roots. In particular, an external module-code Git
    # symlink must not be mistaken for an external legacy space alias.
    ".datacore",
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "2-projects", "4-archive", ".obsidian",
    "dist", "build", ".next", "target",
})


@dataclass(frozen=True)
class Space:
    """One discovered space."""

    path: Path
    name: str
    type: str
    owner: str | None = None
    marked: bool = True
    """False when found only by the legacy glob — it has no marker yet."""
    parent: str | None = None
    """Canonical name of the nearest enclosing space (or declared logical parent)."""
    backend: str = "local"
    """Storage backend: ``"local"`` or ``"http"`` for ``type: remote`` spaces."""
    remote_url: str | None = None
    """Base HTTP(S) URL when ``type == "remote"`` and ``remote.url`` is declared."""

    @property
    def ordinal(self) -> int | None:
        """The local sort prefix, if the directory has one.

        Purely cosmetic and per-install. Never use it as identity.
        """
        head = self.path.name.split("-", 1)[0]
        return int(head) if head.isdigit() else None


_FORBIDDEN_REMOTE_SECRET_KEYS: frozenset[str] = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "bearer",
    "bearer_token",
    "password",
    "passwd",
    "secret",
    "client_secret",
    "api_key",
    "apikey",
    "private_key",
    "authorization",
    "credentials",
    "cookie",
})

_FORBIDDEN_REMOTE_SECRET_SUFFIXES: tuple[str, ...] = (
    "_token",
    "_secret",
    "_password",
    "_passwd",
    "_api_key",
    "_private_key",
)


def _has_forbidden_secret_key(obj: object) -> bool:
    """Return True if a mapping/list tree contains credential-bearing key names."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_lower = key.lower() if isinstance(key, str) else ""
            if (
                key_lower in _FORBIDDEN_REMOTE_SECRET_KEYS
                or key_lower.endswith(_FORBIDDEN_REMOTE_SECRET_SUFFIXES)
            ):
                return True
            if _has_forbidden_secret_key(value):
                return True
    elif isinstance(obj, list):
        for item in obj:
            if _has_forbidden_secret_key(item):
                return True
    return False


def _validate_remote_block(remote_block: object) -> None:
    """Validate the ``remote:`` block for a ``type: remote`` space (DIP-0051)."""
    if not isinstance(remote_block, dict):
        raise ValueError("remote configuration must be a mapping")
    if _has_forbidden_secret_key(remote_block):
        raise ValueError("remote space configuration must not contain credentials")
    url = remote_block.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError("remote.url must be a non-empty string")
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("remote.url must be a valid http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("remote.url must not embed credentials")
    if "auth" in remote_block and remote_block["auth"] is not None:
        if not isinstance(remote_block["auth"], str) or not remote_block["auth"].strip():
            raise ValueError("remote.auth must be a non-empty string")
    if "cache_ttl_seconds" in remote_block and remote_block["cache_ttl_seconds"] is not None:
        ttl = remote_block["cache_ttl_seconds"]
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 0:
            raise ValueError("remote.cache_ttl_seconds must be a non-negative integer")


def data_root() -> Path:
    """The install root. ``DATACORE_ROOT`` wins, else ``~/Data``."""
    return Path(os.environ.get("DATACORE_ROOT", Path.home() / "Data"))


def _configuration(path: Path) -> dict | None:
    marker = path / MARKER
    if not marker.exists() and not marker.is_symlink():
        return None
    if not marker.is_file() or marker.resolve(strict=True) != path.resolve(strict=True) / MARKER:
        raise ValueError('space configuration crosses its directory boundary')
    loaded = yaml.load(marker.read_text(encoding='utf-8'), Loader=UniqueStringKeyLoader)
    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ValueError('space configuration is not a mapping')
    if 'space' in loaded:
        block = loaded['space']
        if not isinstance(block, dict):
            raise ValueError('space marker is not a mapping')
        for key in ('name', 'type', 'owner', 'parent', 'backend'):
            if key in block and block[key] is not None and not isinstance(block[key], str):
                raise ValueError('space identity fields must be strings')
        if 'backend' in loaded and loaded['backend'] is not None and not isinstance(loaded['backend'], str):
            raise ValueError('space backend must be a string')
        if block.get('type') == 'remote':
            if _has_forbidden_secret_key(loaded):
                raise ValueError('remote space configuration must not contain credentials')
            has_nested_remote = 'remote' in block and block['remote'] is not None
            has_top_remote = 'remote' in loaded and loaded['remote'] is not None
            if has_nested_remote and has_top_remote:
                raise ValueError('duplicate remote configuration block')
            remote_block = block['remote'] if has_nested_remote else loaded.get('remote')
            if remote_block is not None:
                _validate_remote_block(remote_block)
    return loaded


def _read_marker_with_config(path: Path, *, strict: bool = False) -> tuple[dict, dict] | None:
    """Return ``(space_block, full_config)`` or None if ``path`` is not a space."""
    try:
        loaded = _configuration(path)
    except (yaml.YAMLError, OSError, UnicodeError, ValueError):
        if strict:
            raise ValueError('space marker unreadable; discovery refused') from None
        # YAML diagnostics include source lines, which may hold credentials or
        # other private configuration. Report the file, never parser excerpts.
        log.warning("space marker unreadable, skipping: %s", path / MARKER)
        return None
    if loaded is None:
        return None
    block = loaded.get("space")
    if not isinstance(block, dict):
        return None
    if strict:
        name = block.get('name')
        if not isinstance(name, str) or not name or name.strip() != name:
            raise ValueError('space identity invalid; discovery refused')
    return block, loaded


def read_marker(path: Path, *, strict: bool = False) -> dict | None:
    """The ``space:`` block from ``path``'s marker, or None if it is not a space.

    Diagnostic discovery logs and excludes malformed or unreadable markers.
    Strict callers instead refuse discovery, so an unreadable identity cannot
    silently remove existing work from an automated admission decision.
    """
    pair = _read_marker_with_config(path, strict=strict)
    return pair[0] if pair is not None else None


def _walk(root: Path, depth: int = 1, *, reject_aliases: bool = False,
          reject_invalid: bool = False, aliases: list[Path] | None = None):
    """Directories worth testing for a marker, breadth-first, depth-bounded."""
    if depth > MAX_DEPTH:
        return
    try:
        entries = sorted(p for p in root.iterdir() if p.is_dir())
    except (PermissionError, OSError):
        if reject_invalid:
            raise ValueError('space traversal incomplete; discovery refused') from None
        return
    for entry in entries:
        if entry.name in SKIP_DIRS:
            continue
        if entry.is_symlink():
            if reject_aliases and _looks_like_space(entry):
                if aliases is None:
                    raise ValueError('space alias crosses its directory boundary')
                aliases.append(entry)
            continue
        yield entry
        yield from _walk(entry, depth + 1, reject_aliases=reject_aliases,
                         reject_invalid=reject_invalid, aliases=aliases)


def _looks_like_space(path: Path) -> bool:
    """Heuristic: does this directory look like a Datacore space?

    A directory must have at least one canonical space artefact to be
    treated as a legacy space.  The checks are ordered strongest-first:

    1. ``.datacore/config.yaml`` — the proper marker (already handled by the
       marker path, but included here for symmetry).
    2. ``org/`` subdirectory — every Datacore space has GTD org files.
    3. ``CLAUDE.base.md`` — every Datacore space has a layered context file.
    4. ``.datacore/events/`` or ``0-inbox/`` — ledger/report spaces may not
       have generated their first Org projection yet.
    5. ``.git`` — existing Git-only spaces still need preflight/recovery before
       their first data file or marker; migration cannot silently omit them.

    A bare ``.datacore/`` directory (e.g. one that contains only a
    ``knowledge.db`` and no subdirectories) does **not** qualify; that
    pattern appears in stray sub-tree directories that accidentally ended
    up at the install root.
    """
    return (
        (path / ".datacore" / "config.yaml").is_file()
        or (path / '.git').exists()
        or (path / '.datacore/events').is_dir()
        or (path / '0-inbox').is_dir()
        or (path / "org").is_dir()
        or (path / "CLAUDE.base.md").is_file()
    )


def _legacy_dirs(root: Path) -> list[Path]:
    """Numbered directories matching ``LEGACY_GLOB`` (``[0-9]*-*/``).

    Two filters narrow the raw glob to directories that are plausibly spaces:

    1. Names ending with a suffix in LEGACY_SKIP_SUFFIXES are excluded —
       they match the glob syntactically but are never spaces (archive
       stores, bare git repos, etc.).
    2. Directories that contain none of the canonical space artefacts
       (``org/``, ``CLAUDE.base.md``, ``.datacore/``) are excluded via
       :func:`_looks_like_space`.  This catches stray sub-tree directories
       (e.g. a ``1-tracks/`` that leaked to the install root) whose names
       happen to match the glob.
    """
    def valid_configuration(path):
        try:
            _configuration(path)
        except (yaml.YAMLError, OSError, UnicodeError, ValueError):
            return False
        # Invalid explicit identity cannot regain admission through a heuristic.
        # A valid older config without a space block remains migratable.
        return True

    return sorted(
        p for p in root.glob(LEGACY_GLOB)
        if p.is_dir()
        and p.name.partition("-")[0].isdigit()
        and not p.is_symlink()
        and not any(p.name.endswith(suffix) for suffix in LEGACY_SKIP_SUFFIXES)
        and valid_configuration(p)
        and _looks_like_space(p)
    )


def _from_marker(path: Path, block: dict, config: dict | None = None) -> Space:
    space_type = str(block.get("type") or "unknown")
    remote_block = block.get("remote")
    if remote_block is None and isinstance(config, dict):
        remote_block = config.get("remote")
    backend = block.get("backend")
    if backend is None and isinstance(config, dict):
        backend = config.get("backend")
    if backend is None:
        backend = "http" if space_type == "remote" else "local"
    remote_url = None
    if isinstance(remote_block, dict) and isinstance(remote_block.get("url"), str):
        remote_url = remote_block["url"].strip()
    return Space(
        path=path,
        name=str(block.get("name") or _implied_name(path)),
        type=space_type,
        owner=block.get("owner"),
        marked=True,
        parent=block.get("parent"),
        backend=str(backend),
        remote_url=remote_url,
    )


def _implied_name(path: Path) -> str:
    """Directory name with any local ordinal prefix stripped."""
    head, _, tail = path.name.partition("-")
    return tail if head.isdigit() and tail else path.name


def discover_spaces(
    root: Path | None = None,
    *,
    types: set[str] | None = None,
    include_legacy: bool = True,
    reject_aliases: bool = False,
    reject_invalid: bool = False,
) -> list[Space]:
    """Every space under ``root``, marker-discovered (and optionally legacy).

    Args:
        root: install root. Defaults to :func:`data_root`.
        types: keep only these ``space.type`` values. Legacy directories have
            no declared type, so a ``types`` filter necessarily excludes them.
        include_legacy: also return ``[0-9]*-*/`` directories that carry no
            marker. Defaults to True: completing migration in one installation
            cannot establish that every supported installation has migrated.
            Identity-sensitive callers may explicitly require marked spaces;
            unknown legacy types never satisfy an explicit type filter.
        reject_aliases: automated writers refuse space symlinks whose targets
            are not independently discovered canonical spaces within the root.
            A redundant compatibility link never adds a space or supplies an
            identity. Code/dependency symlinks stay excluded without traversal.
        reject_invalid: refuse incomplete traversal, malformed configuration
            or incomplete marked identities instead of treating an
            undiscoverable space as absent. Identity-sensitive admission and
            automated writers must not expand work on that basis.

    Returns:
        Spaces sorted by path. Marker-discovered entries win over legacy ones
        for the same directory.
    """
    root = root or data_root()
    found: dict[Path, Space] = {}
    aliases: list[Path] = []

    pair = _read_marker_with_config(root, strict=reject_invalid)
    if pair is not None:
        found[root] = _from_marker(root, pair[0], pair[1])

    for candidate in _walk(root, reject_aliases=reject_aliases, reject_invalid=reject_invalid,
                           aliases=aliases):
        pair = _read_marker_with_config(candidate, strict=reject_invalid)
        if pair is not None:
            found[candidate] = _from_marker(candidate, pair[0], pair[1])

    if include_legacy:
        for path in _legacy_dirs(root):
            if path in found:
                continue
            found[path] = Space(
                path=path,
                name=_implied_name(path),
                type="unknown",
                owner=None,
                marked=False,
            )

    # Never follow aliases to discover work. Only an already validated space
    # may have redundant legacy paths; aliases cannot reach outside the root,
    # skipped directories, or the depth bound. Return canonical entries only.
    if reject_aliases:
        canonical_root = root.resolve(strict=True)
        canonical = {path.resolve(strict=True) for path in found}
        for alias in aliases:
            try:
                target = alias.resolve(strict=True)
                if not target.is_relative_to(canonical_root) or target not in canonical:
                    raise ValueError('unresolved alias')
            except (OSError, RuntimeError, ValueError):
                raise ValueError('space alias has no canonical space within discovery boundary') from None

    # Automatically compute parent for nested spaces (nearest enclosing discovered space).
    resolved_paths = {p: p.resolve() for p in found}
    for path, space in list(found.items()):
        if space.parent is not None:
            continue
        target = resolved_paths[path]
        nearest: Space | None = None
        nearest_depth = -1
        for other_path, other_space in found.items():
            if other_path == path:
                continue
            other_resolved = resolved_paths[other_path]
            if target.is_relative_to(other_resolved):
                depth = len(other_resolved.parts)
                if depth > nearest_depth:
                    nearest = other_space
                    nearest_depth = depth
        if nearest is not None:
            found[path] = replace(space, parent=nearest.name)

    spaces = sorted(found.values(), key=lambda s: s.path)
    if types is not None:
        spaces = [s for s in spaces if s.type in types]
    return spaces


def space_tree(
    root: Path | None = None,
    *,
    types: set[str] | None = None,
    include_legacy: bool = True,
    reject_aliases: bool = False,
    reject_invalid: bool = False,
) -> dict[str, list[Space]]:
    """Hierarchy of discovered spaces keyed by parent space name.

    Returns ``{space_name: [child_Space, ...]}``. Every discovered space is
    present as a key (leaf spaces map to ``[]``), and every space with a
    non-None ``parent`` appears in ``tree[space.parent]``.
    """
    spaces = discover_spaces(
        root,
        types=types,
        include_legacy=include_legacy,
        reject_aliases=reject_aliases,
        reject_invalid=reject_invalid,
    )
    tree: dict[str, list[Space]] = {s.name: [] for s in spaces}
    for space in spaces:
        if space.parent is not None:
            tree.setdefault(space.parent, []).append(space)
    return tree


def discovery_discrepancy(root: Path | None = None) -> tuple[set[Path], set[Path]]:
    """Where marker and glob discovery disagree.

    Returns ``(marker_only, legacy_only)``. ``legacy_only`` is the set that
    would vanish if the glob were dropped today — it must be empty before
    ``include_legacy`` is turned off. ``marker_only`` is the set the glob never
    saw, which is the point of the change.
    """
    root = root or data_root()
    marker = {s.path for s in discover_spaces(root, include_legacy=False)}
    legacy = set(_legacy_dirs(root))
    return marker - legacy, legacy - marker


def find_space(path: Path, root: Path | None = None) -> Space | None:
    """The innermost space containing ``path``, or None.

    Innermost matters once spaces nest: a path inside a client space owned by a
    team space belongs to the client space, not the team one.
    """
    root = root or data_root()
    path = path.resolve()
    best: Space | None = None
    for space in discover_spaces(root):
        try:
            path.relative_to(space.path.resolve())
        except ValueError:
            continue
        if best is None or len(space.path.parts) > len(best.path.parts):
            best = space
    return best


#: The install manifest at the install root. Gitignored; the tracked template is
#: ``install.yaml.example``.
INSTALL = "install.yaml"


def _plain_roles(text: str) -> dict:
    """The top-level ``roles:`` mapping without PyYAML: ``key: value``,
    ``key: [a, b]`` and indented ``- item`` lists. Anything else is skipped."""
    roles: dict = {}
    inside, last = False, None
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            inside = line.strip() == "roles:"
            continue
        if not inside:
            continue
        s = line.strip()
        if s.startswith("- ") and last is not None:
            roles.setdefault(last, [])
            if isinstance(roles[last], list):
                roles[last].append(s[2:].strip().strip("'\""))
            continue
        key, sep, value = s.partition(":")
        if not sep:
            continue
        last, value = key.strip(), value.strip()
        if value.startswith("[") and value.endswith("]"):
            roles[last] = [v.strip().strip("'\"") for v in value[1:-1].split(",") if v.strip()]
        elif value:
            roles[last] = value.strip("'\"")
    return roles


def _role_values(role: str, root: Path | None) -> list[str]:
    try:
        text = (Path(root or data_root()) / INSTALL).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    if yaml is None:
        doc = {"roles": _plain_roles(text)}
    else:
        try:
            doc = yaml.load(text, Loader=UniqueStringKeyLoader)
        except (yaml.YAMLError, ValueError):
            return []
    roles = doc.get("roles") if isinstance(doc, dict) else None
    value = roles.get(role) if isinstance(roles, dict) else None
    if value is None or value == "":
        return []
    base = Path(root or data_root())
    out = []
    for v in value if isinstance(value, list) else [value]:
        p = Path(str(v))
        # A role names a space inside the install, never outside it.
        if not str(v) or p.is_absolute() or ".." in p.parts or len(p.parts) != 1:
            continue
        found = _folder_for(str(v), base)
        if found:
            out.append(found)
    return out


_CONFIG_NAME = re.compile(r"^\s+name:\s*['\"]?([^'\"#\s]+)", re.M)


def _space_name(folder: Path) -> str:
    """A space's stable identity: its config's space name, else the folder name
    without the local ordinal prefix. Readable without PyYAML (launchd, sudo)."""
    try:
        text = (folder / ".datacore" / "config.yaml").read_text(encoding="utf-8")
        head, sep, rest = text.partition("space:")
        m = _CONFIG_NAME.search(rest) if sep else None
        if m:
            return m.group(1)
    except (OSError, UnicodeDecodeError):
        pass
    return _implied_name(folder)


def same_space(ident: object, folder: Path) -> bool:
    """Does a record's space value ``ident`` name the space in ``folder``?

    Compared as bare names on both sides, so ``plur`` and a legacy ``5-plur``
    both match the folder ``3-plur`` on a host that numbers it differently
    (ENG-2026-08-03-047). The folder side is its configured name or its folder
    name without the local prefix."""
    if not isinstance(ident, str) or not ident.strip():
        return False
    want = _implied_name(Path(ident.strip()))
    return want in {_space_name(folder), _implied_name(folder)}


def _folder_for(ident: str, base: Path) -> str | None:
    """The folder holding the space named ``ident`` on THIS install.

    The number prefix is added locally and differs per host (the product space is
    5-plur on one machine and 3-plur on another), so a role names the space --
    ``plur`` -- and never keys off the prefix (ENG-2026-08-03-047). A value written
    with a prefix (``5-plur``) is read as its bare name, so older roles still work."""
    want = _implied_name(Path(ident))
    try:
        dirs = sorted(d for d in base.iterdir() if d.is_dir() and not d.name.startswith("."))
    except OSError:
        return None
    for d in dirs:
        if (d / ".datacore").is_dir() and _space_name(d) == want:
            return d.name
    for d in dirs:
        if _implied_name(d) == want:
            return d.name
    # A space kept inside another space (its own marker, at any depth) is named
    # the same way; it resolves to its path inside the install, e.g. `3-work/lab`.
    try:
        for s in discover_spaces(base):
            if len(s.path.relative_to(base).parts) > 1 and _space_name(s.path) == want:
                return s.path.relative_to(base).as_posix()
    except Exception:
        pass
    return None


def space_for_all(role: str, root: Path | None = None) -> list[str]:
    """Every space this install gives ``role`` (``roles.<role>`` in install.yaml),
    as directory paths relative to the install root, in declared order. Empty
    when unset, so shipped code names no space of anyone's (INS-3)."""
    return _role_values(role, root)


def space_for(role: str, root: Path | None = None, default: str | None = None) -> str | None:
    """The one space holding ``role`` (e.g. ``system``, ``product``), relative to
    the install root; ``default`` when this install declares none.

    The default is a space name too, so it resolves like a role: a caller's
    ``0-personal`` finds this host's personal space whatever its number
    (ENG-2026-08-03-047). A default with no folder here comes back unchanged."""
    found = _role_values(role, root)
    if found:
        return found[0]
    if default:
        p = Path(default)
        if not p.is_absolute() and ".." not in p.parts and len(p.parts) == 1:
            return _folder_for(default, Path(root or data_root())) or default
    return default


def _cli(argv: list[str]) -> int:
    """For shell callers: ``spaces.py role NAME [--root DIR]`` prints one space
    per line, nothing when unset."""
    root = None
    if "--root" in argv:
        i = argv.index("--root")
        if i + 1 >= len(argv):
            print("usage: spaces.py role NAME [--root DIR]")
            return 2
        root = Path(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    if len(argv) != 2 or argv[0] != "role":
        print("usage: spaces.py role NAME [--root DIR]")
        return 2
    out = space_for_all(argv[1], root)
    if out:
        print("\n".join(out))
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_cli(sys.argv[1:]))
