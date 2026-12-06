"""The approvals policy: who approves, which effects need it, and each principal's limits.

Reads `config/approvals_policy.yaml` and the install's own `.local.yaml` beside it. Moved
unchanged from the old ledger's `ledger/policy.py` when that package was deleted (2026-12-06):
the unattended tool guard (`tool_policy`) reads every principal's limits through it.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

DATACORE_ROOT = Path(os.environ.get("DATACORE_ROOT", Path.home() / "Data"))

DEFAULT_POLICY_PATH = DATACORE_ROOT / ".datacore" / "config" / "approvals_policy.yaml"

DEFAULT_APPROVER = "human"
DEFAULT_COSIGN_EFFECTS = frozenset({"email.send", "payment", "prod.deploy"})


class PolicyError(ValueError):
    """Raised by `load_policy` (malformed policy YAML, every problem listed,
    one per line) and by `guarded_append` (a cosign-gated event whose
    `approval_ref` is missing, dangling, or does not name a valid grant --
    the message says exactly which check failed).
    """


@dataclass(frozen=True)
class Policy:
    approver: str
    cosign_effects: frozenset[str]
    # None means "not configured" -- effective_known_effects() falls back
    # to cosign_effects. Kept optional (rather than eagerly resolved at
    # construction) so a bare `Policy(approver=..., cosign_effects=...)`
    # -- as built directly by every pre-existing caller/test -- keeps
    # behaving exactly as it did before this field existed.
    known_effects: frozenset[str] | None = None
    #: Per-principal limits (product description, stage 4): `never_effects`
    #: (refused outright, no grant can allow them), `cosign_effects` (added to
    #: the global set for this principal), `may_delegate_to` (who this
    #: principal may address an item to), `max_creates_per_day`, `max_hops`,
    #: `own_repos` (the principal's own repositories, by push URL: a push that
    #: provably lands in one is not a shared push -- tool_policy.decide),
    #: `standing_grants` (one co-signed effect released for the shell commands
    #: a regex names -- tool_policy.decide).
    #: None means the file declares no principals section; claim_gate applies
    #: its documented defaults then.
    principals: dict | None = None
    #: Arbitration order across principals (stage 5): earlier outranks later.
    arbitration: tuple[str, ...] | None = None

    @property
    def effective_known_effects(self) -> frozenset[str]:
        """The closed effects vocabulary to validate `item.create` effects
        against: `known_effects` when set, else `cosign_effects`."""
        return self.known_effects if self.known_effects is not None else self.cosign_effects


def _with_local_overlay(path: Path, data: dict) -> dict:
    """Merge the install's own principals over the shipped, neutral ones.

    The tracked policy cannot name this install's people and agents (INS-3:
    a fresh install names nothing of ours), so they live in the gitignored
    `<stem>.local.yaml` beside it. A local `principals` entry replaces the
    tracked entry of that name and new names are added; a local
    `arbitration` replaces the tracked order; a local `approver` (one of the
    principals) replaces the placeholder. Nothing else overlays. The
    merged mapping then goes through the same validation as one file, so a
    malformed local entry is refused, never skipped -- skipping would switch
    a principal's limits off.
    """
    local = path.with_name(path.stem + ".local.yaml")
    if not local.exists() and not local.is_symlink():
        return data
    from yaml_safety import UniqueStringKeyLoader
    try:
        extra = yaml.load(local.read_text(encoding="utf-8"), Loader=UniqueStringKeyLoader) or {}
    except (OSError, UnicodeError, ValueError, yaml.YAMLError):
        raise PolicyError('local approvals policy is unreadable or ambiguous') from None
    if not isinstance(extra, dict) or not isinstance(extra.get("principals", {}), dict):
        raise PolicyError(f"approvals policy {local}: 'principals' must be a mapping of name -> limits")
    merged = dict(data)
    if "approver" in extra:
        # THE INSTALL'S OWN APPROVER (owner, 2026-11-18). The tracked file can
        # only carry the placeholder `human`, which names nobody: with nothing
        # local to replace it, the owner's own machines were not the approver
        # and could not assign or reassign a task. The local name must be one
        # of the merged principals -- a name nobody answers to would be the
        # placeholder again.
        name = extra["approver"]
        known = {**(data.get("principals") if isinstance(data.get("principals"), dict) else {}),
                 **extra.get("principals", {})}
        if not isinstance(name, str) or not name:
            raise PolicyError(f"approvals policy {local}: 'approver' must be a non-empty string")
        if name not in known:
            raise PolicyError(f"approvals policy {local}: approver {name!r} is not one of the principals")
        merged["approver"] = name
    if "principals" in extra:
        base = data.get("principals") if isinstance(data.get("principals"), dict) else {}
        merged["principals"] = {**base, **extra["principals"]}
    if "arbitration" in extra:
        merged["arbitration"] = extra["arbitration"]
    return merged


def load_policy(path: Path | None = None) -> Policy:
    """Load the approvals policy from `path` (default: the tracked
    `<DATACORE_ROOT>/.datacore/config/approvals_policy.yaml`).

    A missing file is NOT an error: it returns the default policy
    (`approver="human"`, `cosign_effects={email.send, payment, prod.deploy}`,
    `known_effects` falling back to that same set). A present file must
    have the shape `{version: 1, approver: <str>, cosign_effects: [<str>,
    ...], known_effects: [<str>, ...]?}`; any deviation raises `PolicyError`
    with every problem found listed, one per line. `known_effects` is
    optional -- when absent, `Policy.known_effects` is `None` and
    `effective_known_effects` falls back to `cosign_effects`. Unknown
    top-level keys are ignored (forward compatibility).
    """
    path = Path(path) if path is not None else DEFAULT_POLICY_PATH
    if path is DEFAULT_POLICY_PATH and not path.exists() and not path.is_symlink():
        # THE POLICY BELONGS TO THE INSTALLATION, NOT TO THE DATA ROOT, and on a
        # satellite those are different trees. plur-claw keeps its identity
        # registry in ~/Data (gitignored private overlay, absent from the code
        # checkout) and this policy in ~/.datacore/v2-runner (tracked, absent
        # from ~/Data). No single DATACORE_ROOT gives a working configuration
        # there: point it at the data root and the allowlist is silently
        # inactive; point it at the runner and every writer is unregistered.
        #
        # Measured 2026-09-18: `data` was permitted to delegate to `winston`
        # twice, although approvals_policy.yaml gives data `may_delegate_to:
        # [miles]`, because `load_policy()` found no file and returned the
        # default whose `principals` is None -- which switches the whole stage-4
        # gate off rather than refusing anything.
        #
        # Same resolution as `job_verify._default_manifest_path`: the data root
        # first, so an operator's own policy always wins, then the one shipped
        # beside this code, which is the tracked canonical file. Falling back to
        # NO policy is not the safe default -- it is the permissive one.
        beside = Path(__file__).resolve().parents[1] / "config" / "approvals_policy.yaml"
        if beside.exists():
            path = beside
    if not path.exists() and not path.is_symlink():
        return Policy(approver=DEFAULT_APPROVER, cosign_effects=DEFAULT_COSIGN_EFFECTS)

    from yaml_safety import UniqueStringKeyLoader
    try:
        data = yaml.load(path.read_text(encoding='utf-8'), Loader=UniqueStringKeyLoader)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError):
        raise PolicyError('approvals policy is unreadable or ambiguous') from None

    if not isinstance(data, dict):
        raise PolicyError(
            f"approvals policy {path}: root must be a mapping (got {type(data).__name__})"
        )
    data = _with_local_overlay(path, data)

    errors: list[str] = []

    if "version" not in data:
        errors.append(f"{path}: missing required 'version' field (must be 1)")
    elif type(data["version"]) is not int or data["version"] != 1:
        errors.append(f"{path}: 'version' must be integer 1")

    approver = data.get("approver")
    if "approver" not in data:
        errors.append(f"{path}: missing required 'approver' field")
    elif not isinstance(approver, str) or not approver:
        errors.append(f"{path}: 'approver' must be a non-empty string")

    raw_effects = data.get("cosign_effects")
    cosign_effects: frozenset[str] = frozenset()
    if "cosign_effects" not in data:
        errors.append(f"{path}: missing required 'cosign_effects' field")
    elif not isinstance(raw_effects, list) or not all(
        isinstance(e, str) and e for e in raw_effects
    ):
        errors.append(
            f"{path}: 'cosign_effects' must be a list of non-empty strings"
        )
    else:
        cosign_effects = frozenset(raw_effects)

    known_effects: frozenset[str] | None = None
    if "known_effects" in data:
        raw_known = data.get("known_effects")
        if not isinstance(raw_known, list) or not all(
            isinstance(e, str) and e for e in raw_known
        ):
            errors.append(
                f"{path}: 'known_effects' must be a list of non-empty strings"
            )
        else:
            known_effects = frozenset(raw_known)

    principals: dict | None = None
    if "principals" in data:
        raw_p = data.get("principals")
        if not isinstance(raw_p, dict):
            errors.append(f"{path}: 'principals' must be a mapping of name -> limits")
        else:
            principals = {}
            for name, lim in raw_p.items():
                if not isinstance(lim, dict):
                    errors.append(f"{path}: each principals entry must be a mapping"); continue
                for k in ("never_effects", "cosign_effects", "may_delegate_to"):
                    v = lim.get(k)
                    if v is not None and not (isinstance(v, list) and all(isinstance(e, str) and e for e in v)):
                        errors.append(f"{path}: principals entry '{k}' must be a list of non-empty strings")
                for k in ("max_creates_per_day", "max_hops"):
                    v = lim.get(k)
                    if v is not None and not (type(v) is int and v >= 0):
                        errors.append(f"{path}: principals entry '{k}' must be a non-negative integer")
                # own_repos: regexes over a push destination's URL naming the
                # principal's own repositories; tool_policy releases push.shared
                # (only that) for a push that provably lands in one of them.
                v = lim.get("own_repos")
                if v is not None:
                    if not (isinstance(v, list) and all(isinstance(e, str) and e for e in v)):
                        errors.append(f"{path}: principals entry 'own_repos' must be a list of non-empty strings")
                    else:
                        for rx in v:
                            try:
                                re.compile(rx)
                            except re.error:
                                errors.append(f"{path}: principals entry 'own_repos' has an invalid pattern")
                # standing_grants: [{effect, command, why?}] -- one co-signed
                # effect released for the shell commands `command` (a regex)
                # names; tool_policy judges it per command, never for a
                # never-effect or a per-transaction one.
                v = lim.get("standing_grants")
                if v is not None:
                    if not isinstance(v, list):
                        errors.append(f"{path}: principals entry 'standing_grants' must be a list")
                    else:
                        for g in v:
                            if not (isinstance(g, dict) and set(g) <= {"effect", "command", "why"}
                                    and isinstance(g.get("effect"), str) and g["effect"]
                                    and isinstance(g.get("command"), str) and g["command"]
                                    and isinstance(g.get("why", ""), str)):
                                errors.append(f"{path}: principals entry 'standing_grants' items must be "
                                              f"{{effect, command, why?}} with non-empty strings")
                                continue
                            try:
                                re.compile(g["command"])
                            except re.error:
                                errors.append(f"{path}: principals entry 'standing_grants' has an invalid pattern")
                unknown = sorted(set(lim) - {"never_effects", "cosign_effects", "may_delegate_to",
                                             "max_creates_per_day", "max_hops", "own_repos",
                                             "standing_grants"})
                if unknown:
                    errors.append(f"{path}: principals entry has unknown key(s)")
                principals[str(name)] = dict(lim)
    arbitration: tuple[str, ...] | None = None
    if "arbitration" in data:
        raw_a = data.get("arbitration")
        if not (isinstance(raw_a, list) and all(isinstance(e, str) and e for e in raw_a)):
            errors.append(f"{path}: 'arbitration' must be a list of non-empty principal names")
        else:
            arbitration = tuple(raw_a)
    if errors:
        raise PolicyError("\n".join(errors))

    return Policy(approver=approver, cosign_effects=cosign_effects, known_effects=known_effects,
                  principals=principals, arbitration=arbitration)
