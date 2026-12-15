"""HarnessKernel: uniform Datacore governance engine across all agent harnesses.

Provides one fail-closed implementation of:
  1. Tool-call normalization + policy evaluation (tool_policy.evaluate_hook)
  2. Principal resolution & anti-impersonation (DIP-0044)
  3. Canonical task-ledger operations (DIP-0034 via taskledger.py)
  4. Monthly budget ceiling enforcement
  5. Structured JSON evidence receipts (DIP-0038 / DIP-0041)

This module is a runtime policy guard, not an OS security boundary. Hosts
executing untrusted tasks must supply an independent OS sandbox and
credential isolation.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import socket
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from .normalize import normalize_calls  # noqa: E402


# ── Exceptions (all fail-closed) ─────────────────────────────────────────────

class GovernanceError(PermissionError):
    """Base error for any Datacore harness governance refusal."""


class PrincipalError(GovernanceError):
    """Actor or principal could not be resolved or verified."""


class ImpersonationError(GovernanceError):
    """Caller attempted to act or write under another principal's identity."""


class BudgetExceededError(GovernanceError):
    """Configured spending ceiling has been reached or exceeded."""


class LedgerRuleError(GovernanceError):
    """Task-ledger governance rule refused the operation (e.g. agent self-close)."""


# ── Structured result types ──────────────────────────────────────────────────

@dataclass(frozen=True)
class PrincipalInfo:
    actor: str
    principal: str
    source: str
    writes_as: tuple[str, ...] = ()
    is_human: bool = False
    writer_id: str = ""

    def allows_actor(self, requested: str) -> bool:
        if not isinstance(requested, str) or not requested.strip():
            return False
        base = requested.split("@", 1)[0].strip().lower()
        return base in ({self.actor, self.principal} | set(self.writes_as))

    def to_dict(self) -> dict[str, Any]:
        return {
            "actor": self.actor,
            "principal": self.principal,
            "source": self.source,
            "writes_as": list(self.writes_as),
            "is_human": self.is_human,
            "writer_id": self.writer_id,
        }


@dataclass(frozen=True)
class BudgetDecision:
    allow: bool
    spent_usd: float
    ceiling_usd: float
    remaining_usd: float | None
    reason: str
    receipt: dict[str, Any] | None = None

    @property
    def blocked(self) -> bool:
        return not self.allow

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow": self.allow,
            "blocked": self.blocked,
            "spent_usd": self.spent_usd,
            "ceiling_usd": self.ceiling_usd,
            "remaining_usd": self.remaining_usd,
            "reason": self.reason,
            "receipt": self.receipt,
        }


@dataclass
class PolicyResult:
    allow: bool
    tool_name: str
    canonical_tool: str = ""
    reason: str = ""
    kind: str = "allow"  # allow | deny | budget | impersonation | error
    effects: list[str] = field(default_factory=list)
    harness: str = "generic"
    principal: str = ""
    receipt: dict[str, Any] | None = None

    @property
    def blocked(self) -> bool:
        return not self.allow

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow": self.allow,
            "blocked": self.blocked,
            "tool_name": self.tool_name,
            "canonical_tool": self.canonical_tool,
            "reason": self.reason,
            "kind": self.kind,
            "effects": list(self.effects),
            "harness": self.harness,
            "principal": self.principal,
            "receipt": self.receipt,
        }


# ── Authorship / ledger-impersonation patterns ───────────────────────────────

_LEDGER_CTX_RE = re.compile(
    r"taskledger|EventLog|Ledger\s*\(|ledger/|DATACORE_LEDGER_WRITER|\.datacore/events"
)
_ACTOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"--actor(?:=|\s+)['\"]?([A-Za-z0-9._-]+)"),
    re.compile(r"--writer(?:=|\s+)['\"]?([A-Za-z0-9._-]+)@[A-Za-z0-9._-]+"),
    re.compile(r"\bDATACORE_ACTOR=['\"]?([A-Za-z0-9._-]+)"),
    re.compile(r"\bDATACORE_LEDGER_WRITER=['\"]?([A-Za-z0-9._-]+)@[A-Za-z0-9._-]+"),
    re.compile(r"\bactor\s*=\s*['\"]([A-Za-z0-9._-]+)['\"]"),
    re.compile(r"\bwriter\s*=\s*['\"]([A-Za-z0-9._-]+)@[A-Za-z0-9._-]+['\"]"),
    re.compile(r"Ledger\s*\([^,)]+,\s*['\"]([A-Za-z0-9._-]+)@[A-Za-z0-9._-]+['\"]"),
    re.compile(r"EventLog\s*\([^,)]+,\s*['\"]([A-Za-z0-9._-]+)['\"]"),
)


def _extract_ledger_actors(text: str) -> list[str]:
    """Return actor names targeted by a ledger-writing tool call."""
    if not text or not _LEDGER_CTX_RE.search(text):
        return []
    found: list[str] = []
    for rx in _ACTOR_PATTERNS:
        for match in rx.finditer(text):
            val = match.group(1).strip().lower()
            if val and val not in found:
                found.append(val)
    return found


def _short_host() -> str:
    return socket.gethostname().split(".")[0].lower() or "localhost"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# ── HarnessKernel ────────────────────────────────────────────────────────────

class HarnessKernel:
    """Unified governance kernel shared by every Datacore harness adapter."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        policy_path: Path | str | None = None,
        effects_path: Path | str | None = None,
        principals_path: Path | str | None = None,
        identity_file: Path | str | None = None,
        infra_path: Path | str | None = None,
        space_dir: Path | str | None = None,
        receipt_dir: Path | str | None = None,
        budget_spent_usd: float | None = None,
        budget_ceiling_usd: float | None = None,
        human_actors: Iterable[str] | None = None,
        allow_agent_self_close: bool = False,
        harness_name: str = "generic",
    ) -> None:
        self._env = dict(env) if env is not None else None
        self.policy_path = Path(policy_path) if policy_path is not None else None
        self.effects_path = Path(effects_path) if effects_path is not None else None
        self.principals_path = Path(principals_path) if principals_path is not None else None
        self.identity_file = Path(identity_file) if identity_file is not None else None
        self.infra_path = Path(infra_path) if infra_path is not None else None
        self.space_dir = Path(space_dir) if space_dir is not None else None
        self.receipt_dir = Path(receipt_dir) if receipt_dir is not None else None
        self.budget_spent_usd = budget_spent_usd
        self.budget_ceiling_usd = budget_ceiling_usd
        self.human_actors = frozenset(
            a.strip().lower() for a in (human_actors or ()) if isinstance(a, str) and a.strip()
        )
        self.allow_agent_self_close = bool(allow_agent_self_close)
        self.harness_name = (harness_name or "generic").strip().lower()
        self._receipts: list[dict[str, Any]] = []

    @property
    def receipts(self) -> list[dict[str, Any]]:
        """In-memory log of receipts emitted by this kernel instance."""
        return list(self._receipts)

    def _active_env(self) -> dict[str, str]:
        return dict(self._env) if self._env is not None else dict(os.environ)

    def _load_effects(self) -> dict[str, dict] | None:
        if self.effects_path is None:
            return None
        import tool_policy
        return tool_policy.load_effects(self.effects_path)

    def _approver_name(self) -> str | None:
        try:
            from approvals_policy import load_policy
            policy = load_policy(self.policy_path)
            return (policy.approver or "").strip().lower() or None
        except Exception:  # noqa: BLE001
            return None

    # ── 1. Principal resolution & anti-impersonation (DIP-0044) ──────────────

    def resolve_principal(self) -> PrincipalInfo:
        """Resolve the active actor and principal via DIP-0044 rules (fail closed)."""
        import actor_identity

        env = self._active_env()
        env_actor = (env.get("DATACORE_ACTOR") or "").strip().lower()
        env_principal = (env.get("DATACORE_POLICY_PRINCIPAL") or "").strip().lower()
        env_writer = (env.get("DATACORE_LEDGER_WRITER") or "").strip()

        actor: str | None = None
        source = "none"

        if env_actor:
            actor = env_actor
            source = "env"
        elif self.identity_file is not None:
            declared = (actor_identity._parse_env_file(self.identity_file).get("DATACORE_ACTOR") or "").strip().lower()
            if declared:
                actor = declared
                source = "identity.env"
        elif self._env is None:
            resolved_actor, resolved_src = actor_identity.resolve(
                identity_file=self.identity_file,
                infra=self.infra_path,
            )
            if resolved_actor:
                actor = resolved_actor
                source = resolved_src

        if not actor and self.infra_path is not None:
            reg_actor = actor_identity.registry_actor(infra=self.infra_path)
            if reg_actor:
                actor = reg_actor
                source = "registry"

        if not actor and env_principal:
            actor = env_principal
            source = "env.principal"

        if not actor:
            raise PrincipalError(
                "no actor or principal declared (DIP-0044): set DATACORE_ACTOR or DATACORE_POLICY_PRINCIPAL"
            )

        # Look up in principals registry when configured or available.
        principal_name: str | None = None
        entry: dict[str, Any] = {}
        registry_loaded = False

        if self.principals_path is not None:
            ps = actor_identity.principals(self.principals_path)
            registry_loaded = bool(ps)
            principal_name, entry = actor_identity.principal_of(actor, path=self.principals_path)
            if principal_name is None and env_principal and env_principal in ps:
                principal_name = env_principal
                entry = ps[env_principal]
            if registry_loaded and principal_name is None:
                raise PrincipalError(f"actor {actor!r} has no declared principal in {self.principals_path}")
        elif not env_principal:
            # No explicit DATACORE_POLICY_PRINCIPAL override: consult default registry strictly.
            try:
                ps = actor_identity.principals()
                registry_loaded = bool(ps)
                principal_name, entry = actor_identity.principal_of(actor)
            except ValueError as exc:
                raise PrincipalError(str(exc)) from exc
            if registry_loaded and principal_name is None:
                raise PrincipalError(f"actor {actor!r} has no declared principal in registry")

        if principal_name is None:
            principal_name = env_principal or actor

        # If both DATACORE_ACTOR and DATACORE_POLICY_PRINCIPAL were set with a registry,
        # verify they agree (prevent env spoofing).
        if env_actor and env_principal and registry_loaded:
            if principal_name != env_principal and env_actor != env_principal:
                writes = {actor_identity.base_writer(w) for w in (entry.get("writes_as") or []) if isinstance(w, str)}
                if env_principal not in writes:
                    raise PrincipalError(
                        f"actor {env_actor!r} belongs to principal {principal_name!r}, not {env_principal!r}"
                    )

        writes_as_set = {actor, principal_name}
        for w in entry.get("writes_as") or []:
            if isinstance(w, str) and w.strip():
                writes_as_set.add(actor_identity.base_writer(w))

        approver = self._approver_name()
        entry_kind = str(entry.get("kind") or entry.get("type") or entry.get("role") or "").strip().lower()
        is_human = bool(
            entry.get("human") is True
            or entry_kind in ("human", "owner")
            or actor in self.human_actors
            or principal_name in self.human_actors
            or (approver is not None and (actor == approver or principal_name == approver))
        )

        if env_writer and "@" in env_writer:
            writer_actor = env_writer.split("@", 1)[0].strip().lower()
            if writer_actor not in writes_as_set:
                raise ImpersonationError(
                    f"DATACORE_LEDGER_WRITER {env_writer!r} does not match active principal {principal_name!r}"
                )
            writer_id = env_writer
        else:
            writer_id = f"{actor}@{_short_host()}"

        return PrincipalInfo(
            actor=actor,
            principal=principal_name,
            source=source,
            writes_as=tuple(sorted(writes_as_set)),
            is_human=is_human,
            writer_id=writer_id,
        )

    def assert_actor(self, requested_actor: str) -> PrincipalInfo:
        """Verify that `requested_actor` belongs to the active principal; refuse impersonation."""
        me = self.resolve_principal()
        if not isinstance(requested_actor, str) or not requested_actor.strip():
            self.emit_receipt(
                "principal.assert",
                me.principal,
                "assert_actor",
                "deny",
                {"requested_actor": str(requested_actor), "reason": "empty actor"},
            )
            raise ImpersonationError("principal impersonation refused: requested actor is empty")
        if not me.allows_actor(requested_actor):
            reason = (
                f"principal impersonation refused: active actor {me.actor!r} "
                f"(principal {me.principal!r}) may not act as {requested_actor!r}"
            )
            self.emit_receipt(
                "principal.assert",
                me.principal,
                "assert_actor",
                "deny",
                {"requested_actor": requested_actor, "active_actor": me.actor, "reason": reason},
            )
            raise ImpersonationError(reason)
        return me

    # ── 2. Budget enforcement ────────────────────────────────────────────────

    def check_budget(self, spent_usd: float, ceiling_usd: float) -> BudgetDecision:
        """Enforce monthly spend ceiling; refuse cleanly when `ceiling_usd > 0 and spent_usd >= ceiling_usd`."""
        try:
            spent = float(spent_usd)
            ceiling = float(ceiling_usd)
        except (TypeError, ValueError):
            receipt = self.emit_receipt(
                "budget.check",
                self._best_effort_principal(),
                "budget",
                "deny",
                {"reason": "invalid budget values"},
            )
            return BudgetDecision(
                allow=False,
                spent_usd=0.0,
                ceiling_usd=0.0,
                remaining_usd=0.0,
                reason="invalid budget values; call refused (fail closed)",
                receipt=receipt,
            )

        if not (math.isfinite(spent) and math.isfinite(ceiling)) or spent < 0 or ceiling < 0:
            receipt = self.emit_receipt(
                "budget.check",
                self._best_effort_principal(),
                "budget",
                "deny",
                {"reason": "non-finite or negative budget values"},
            )
            return BudgetDecision(
                allow=False,
                spent_usd=spent if math.isfinite(spent) else 0.0,
                ceiling_usd=ceiling if math.isfinite(ceiling) else 0.0,
                remaining_usd=0.0,
                reason="invalid negative or non-finite budget values; call refused (fail closed)",
                receipt=receipt,
            )

        if ceiling > 0 and spent >= ceiling:
            reason = f"monthly budget ceiling exceeded: spent ${spent:.2f} >= ceiling ${ceiling:.2f}"
            receipt = self.emit_receipt(
                "budget.check",
                self._best_effort_principal(),
                "budget",
                "deny",
                {"spent_usd": spent, "ceiling_usd": ceiling, "reason": reason},
            )
            return BudgetDecision(
                allow=False,
                spent_usd=spent,
                ceiling_usd=ceiling,
                remaining_usd=0.0,
                reason=reason,
                receipt=receipt,
            )

        remaining = round(max(0.0, ceiling - spent), 6) if ceiling > 0 else None
        receipt = self.emit_receipt(
            "budget.check",
            self._best_effort_principal(),
            "budget",
            "allow",
            {"spent_usd": spent, "ceiling_usd": ceiling, "remaining_usd": remaining},
        )
        return BudgetDecision(
            allow=True,
            spent_usd=spent,
            ceiling_usd=ceiling,
            remaining_usd=remaining,
            reason="within budget",
            receipt=receipt,
        )

    def _best_effort_principal(self) -> str:
        try:
            return self.resolve_principal().principal
        except Exception:  # noqa: BLE001
            return "unknown"

    # ── 3. Structured JSON evidence receipts (DIP-0038 / DIP-0041) ───────────

    def emit_receipt(
        self,
        operation: str,
        principal: str,
        tool_name: str,
        decision: str | Mapping[str, Any] | PolicyResult,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Emit a structured JSON evidence receipt (DIP-0038 / DIP-0041)."""
        if isinstance(decision, PolicyResult):
            decision_value = "allow" if decision.allow else decision.kind
        elif isinstance(decision, Mapping):
            decision_value = str(decision.get("decision") or ("allow" if decision.get("allow") else "deny"))
        else:
            decision_value = str(decision)

        safe_meta: dict[str, Any] = {}
        for k, v in (metadata or {}).items():
            # Never store raw secret-bearing command bodies verbatim in receipts.
            if k in ("command", "cmd", "CommandLine", "raw_input", "tool_input"):
                raw_str = json.dumps(v, sort_keys=True, ensure_ascii=False) if not isinstance(v, str) else v
                safe_meta[f"{k}_sha256"] = hashlib.sha256(raw_str.encode("utf-8")).hexdigest()[:16]
            else:
                safe_meta[str(k)] = v

        body: dict[str, Any] = {
            "schema": "datacore.harness.receipt.v1",
            "receipt_id": uuid.uuid4().hex,
            "timestamp": _utc_now(),
            "harness": self.harness_name,
            "operation": str(operation),
            "principal": str(principal),
            "tool_name": str(tool_name),
            "decision": decision_value,
            "metadata": safe_meta,
        }
        digest = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        receipt = {**body, "sha256": digest}
        self._receipts.append(receipt)

        if self.receipt_dir is not None:
            try:
                self.receipt_dir.mkdir(parents=True, exist_ok=True)
                path = self.receipt_dir / f"{self.harness_name}-receipts.jsonl"
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(receipt, sort_keys=True, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return receipt

    # ── 4. Tool evaluation (normalize + budget + authorship + tool_policy) ───

    def evaluate_tool(
        self,
        tool_name: str,
        tool_input: Any,
        *,
        harness: str | None = None,
        record: bool = True,
        derived_paths: list[str] | None = None,
        tool_kind: str | None = None,
        cwd: str | None = None,
    ) -> PolicyResult:
        """Normalize and evaluate a tool call through `tool_policy.evaluate_hook` (fail closed)."""
        active_harness = (harness or self.harness_name or "generic").strip().lower()
        principal_str = "unknown"
        canonical_name = str(tool_name) if isinstance(tool_name, str) else ""

        try:
            # 1. Budget gate (when configured on the kernel)
            if self.budget_ceiling_usd is not None and self.budget_spent_usd is not None:
                budget = self.check_budget(self.budget_spent_usd, self.budget_ceiling_usd)
                if budget.blocked:
                    return PolicyResult(
                        allow=False,
                        tool_name=str(tool_name),
                        canonical_tool=canonical_name,
                        reason=budget.reason,
                        kind="budget",
                        harness=active_harness,
                        principal=self._best_effort_principal(),
                        receipt=budget.receipt,
                    )

            # 2. Normalize tool name & arguments (fail closed on missing shell command)
            calls = normalize_calls(
                tool_name,
                tool_input,
                harness=active_harness,
                derived_paths=derived_paths,
                tool_kind=tool_kind,
                cwd=cwd,
                strict_shell=True,
            )
            canonical_name = calls[0][0] if calls else str(tool_name)

            # 3. Resolve principal (fail closed if undeclared)
            me = self.resolve_principal()
            principal_str = me.principal

            # 4. Anti-impersonation check on ledger-writing calls
            import tool_policy
            for norm_name, norm_input in calls:
                text = tool_policy.call_text(norm_input, norm_name)
                for target_actor in _extract_ledger_actors(text):
                    if not me.allows_actor(target_actor):
                        reason = (
                            f"principal impersonation refused: active actor {me.actor!r} "
                            f"(principal {me.principal!r}) may not write ledger as {target_actor!r}"
                        )
                        receipt = self.emit_receipt(
                            "tool.evaluate",
                            principal_str,
                            norm_name,
                            "deny",
                            {
                                "harness": active_harness,
                                "raw_tool": tool_name,
                                "kind": "impersonation",
                                "target_actor": target_actor,
                                "reason": reason,
                            },
                        )
                        return PolicyResult(
                            allow=False,
                            tool_name=str(tool_name),
                            canonical_tool=norm_name,
                            reason=reason,
                            kind="impersonation",
                            effects=["principal.impersonation"],
                            harness=active_harness,
                            principal=principal_str,
                            receipt=receipt,
                        )

            # 5. Policy evaluation via canonical tool_policy.evaluate_hook
            env = self._active_env()
            env.setdefault("DATACORE_POLICY_PRINCIPAL", me.principal)
            if self.space_dir is not None and not env.get("DATACORE_POLICY_SPACE"):
                env["DATACORE_POLICY_SPACE"] = str(self.space_dir)

            effects = self._load_effects()
            for norm_name, norm_input in calls:
                payload: dict[str, Any] = {"tool_name": norm_name, "tool_input": norm_input}
                if cwd:
                    payload["cwd"] = cwd
                out = tool_policy.evaluate_hook(
                    payload,
                    env=env,
                    record=record,
                    effects=effects,
                    policy_path=self.policy_path,
                )
                if out is not None:
                    spec = out.get("hookSpecificOutput") or {}
                    reason = str(spec.get("permissionDecisionReason") or "refused by Datacore tool policy")
                    hit_effects = sorted(tool_policy.classify(norm_name, norm_input, effects))
                    receipt = self.emit_receipt(
                        "tool.evaluate",
                        principal_str,
                        norm_name,
                        "deny",
                        {
                            "harness": active_harness,
                            "raw_tool": tool_name,
                            "effects": hit_effects,
                            "reason": reason[:300],
                        },
                    )
                    return PolicyResult(
                        allow=False,
                        tool_name=str(tool_name),
                        canonical_tool=norm_name,
                        reason=reason,
                        kind="deny",
                        effects=hit_effects,
                        harness=active_harness,
                        principal=principal_str,
                        receipt=receipt,
                    )

            receipt = self.emit_receipt(
                "tool.evaluate",
                principal_str,
                canonical_name,
                "allow",
                {"harness": active_harness, "raw_tool": tool_name},
            )
            return PolicyResult(
                allow=True,
                tool_name=str(tool_name),
                canonical_tool=canonical_name,
                reason="allowed",
                kind="allow",
                harness=active_harness,
                principal=principal_str,
                receipt=receipt,
            )
        except Exception as exc:  # noqa: BLE001 — fail closed on any error
            reason = f"execution policy refusal ({type(exc).__name__}: {exc})"
            receipt = self.emit_receipt(
                "tool.evaluate",
                principal_str,
                canonical_name or str(tool_name),
                "error",
                {"harness": active_harness, "error": type(exc).__name__, "reason": reason[:300]},
            )
            return PolicyResult(
                allow=False,
                tool_name=str(tool_name),
                canonical_tool=canonical_name,
                reason=reason,
                kind="error",
                harness=active_harness,
                principal=principal_str,
                receipt=receipt,
            )

    # ── 5. Canonical taskledger.py wrappers (DIP-0034) ───────────────────────

    def _writer_for(self, actor: str | None = None) -> tuple[PrincipalInfo, str]:
        me = self.assert_actor(actor) if actor is not None else self.resolve_principal()
        if actor is not None and "@" in actor:
            writer_id = actor.strip()
        elif actor is not None:
            writer_id = f"{actor.strip().lower()}@{_short_host()}"
        else:
            writer_id = me.writer_id
        return me, writer_id

    def ledger_create_task(
        self,
        space_dir: Path | str,
        title: str,
        *,
        state: str = "TODO",
        actor: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Create a task in the space's canonical taskledger (DIP-0034)."""
        import taskledger

        me, writer = self._writer_for(actor)
        repo = Path(space_dir)
        led = taskledger.Ledger(repo, writer)
        tid = led.add(title, state=state, **fields)
        receipt = self.emit_receipt(
            "ledger.create",
            me.principal,
            "taskledger.add",
            "allow",
            {"task_id": tid, "writer": writer, "state": state},
        )
        return {"ok": True, "task_id": tid, "writer": writer, "state": state, "receipt": receipt}

    def ledger_claim_task(
        self,
        space_dir: Path | str,
        task_id: str,
        *,
        actor: str | None = None,
    ) -> dict[str, Any]:
        """Claim a task in the space's canonical taskledger (DIP-0034)."""
        import taskledger

        me, writer = self._writer_for(actor)
        repo = Path(space_dir)
        state_map, _ = taskledger.state_of(repo)
        task = state_map.get(task_id)
        if task is None:
            raise LedgerRuleError(f"cannot claim unknown task {task_id!r}")
        if task.get("state") in taskledger.FINAL:
            raise LedgerRuleError(f"cannot claim closed task {task_id!r}")
        led = taskledger.Ledger(repo, writer)
        event = led.claim(task_id)
        refusals = taskledger.refused(repo, event)
        if refusals:
            raise LedgerRuleError("; ".join(refusals))
        receipt = self.emit_receipt(
            "ledger.claim",
            me.principal,
            "taskledger.claim",
            "allow",
            {"task_id": task_id, "writer": writer},
        )
        return {"ok": True, "task_id": task_id, "writer": writer, "event": event, "receipt": receipt}

    def ledger_set_review(
        self,
        space_dir: Path | str,
        task_id: str,
        *,
        actor: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Move a task to REVIEW state in the canonical taskledger (DIP-0034)."""
        import taskledger

        me, writer = self._writer_for(actor)
        repo = Path(space_dir)
        state_map, _ = taskledger.state_of(repo)
        if task_id not in state_map:
            raise LedgerRuleError(f"cannot review unknown task {task_id!r}")
        led = taskledger.Ledger(repo, writer)
        event = led.set(task_id, state="REVIEW", **fields)
        refusals = taskledger.refused(repo, event)
        if refusals:
            raise LedgerRuleError("; ".join(refusals))
        receipt = self.emit_receipt(
            "ledger.review",
            me.principal,
            "taskledger.set",
            "allow",
            {"task_id": task_id, "writer": writer, "state": "REVIEW"},
        )
        return {"ok": True, "task_id": task_id, "writer": writer, "state": "REVIEW", "event": event, "receipt": receipt}

    def ledger_close_task(
        self,
        space_dir: Path | str,
        task_id: str,
        *,
        state: str = "DONE",
        actor: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Close a task in the canonical taskledger, enforcing no agent self-close.

        An agent principal cannot mark its own task `DONE` (and cannot mark tasks
        `DONE` at all unless `allow_agent_self_close=True` is explicitly configured).
        Closing is checked BEFORE appending so a refused close never pollutes the
        append-only log.
        """
        import taskledger

        me, writer = self._writer_for(actor)
        repo = Path(space_dir)
        target_state = str(state).strip().upper()
        state_map, _ = taskledger.state_of(repo)
        task = state_map.get(task_id)
        if task is None:
            raise LedgerRuleError(f"cannot close unknown task {task_id!r}")

        if target_state == "DONE":
            worker_actor = taskledger.actor(task.get("worker"))
            writer_actor = taskledger.actor(writer)
            if not me.is_human and not self.allow_agent_self_close:
                reason = (
                    f"agent principal {me.principal!r} cannot mark task {task_id!r} DONE; "
                    f"a human actor must confirm completion"
                )
                self.emit_receipt(
                    "ledger.close",
                    me.principal,
                    "taskledger.set",
                    "deny",
                    {"task_id": task_id, "writer": writer, "reason": reason},
                )
                raise LedgerRuleError(reason)
            if worker_actor and worker_actor == writer_actor:
                reason = (
                    f"actor {writer_actor!r} cannot mark its own task {task_id!r} DONE; "
                    f"another actor must confirm completion"
                )
                self.emit_receipt(
                    "ledger.close",
                    me.principal,
                    "taskledger.set",
                    "deny",
                    {"task_id": task_id, "writer": writer, "reason": reason},
                )
                raise LedgerRuleError(reason)

        led = taskledger.Ledger(repo, writer)
        event = led.set(task_id, state=target_state, **fields)
        refusals = taskledger.refused(repo, event)
        if refusals:
            raise LedgerRuleError("; ".join(refusals))
        receipt = self.emit_receipt(
            "ledger.close",
            me.principal,
            "taskledger.set",
            "allow",
            {"task_id": task_id, "writer": writer, "state": target_state},
        )
        return {
            "ok": True,
            "task_id": task_id,
            "writer": writer,
            "state": target_state,
            "event": event,
            "receipt": receipt,
        }

    def ledger_check(self, space_dir: Path | str) -> dict[str, Any]:
        """Validate the hash chain and replay rules of the space's canonical taskledger."""
        import taskledger

        repo = Path(space_dir)
        chain_problems = taskledger.check(repo)
        state_map, fold_problems = taskledger.state_of(repo)
        return {
            "ok": len(chain_problems) == 0 and len(fold_problems) == 0,
            "problems": chain_problems,
            "fold_problems": fold_problems,
            "task_count": len(state_map),
        }
