"""Datacore principal plugin for Hermes (DIP-0044, datacore#30).

WHY THIS EXISTS. A Hermes agent knew who it was only if a skill file said so,
and nothing checked. On 2026-09-06 and again on 2026-09-07 the geo cadence on
hermes followed a skill that said `EventLog(actor='winston', ...)`, wrote a
task into 5-plur's winston log, and the fleet verifier reported
"5-plur/winston by tris" the next morning — twice, after the fact. Meanwhile
the tool-call policy that guards nightshift and Miles (datacore#30) had no
Hermes equivalent at all: Winston, the principal whose registry entry says
`permission_mode: propose`, was the least governed agent in the fleet.

WHAT IT DOES. Three things, all from the registry the fleet already keeps:

  identity   The host's actor and principal (registry/principals.yaml) are
             written into Hermes's own always-injected memory file at session
             start, inside a marked block that is rewritten, never appended.
             `datacore_whoami` returns the same record as a tool.

  authorship A pre_tool_call gate refuses a call that would write the ledger
             under a DIFFERENT declared principal's name. Only a
             declared-against-declared mismatch is refused by this diagnostic.
             An unresolved local identity separately refuses all tool execution.
             This textual diagnostic does not constrain arbitrary same-user code.

  policy     Every acting tool call goes through tool_policy.evaluate_hook —
             the same classifier, the same approvals_policy.yaml limits, the
             same `metric.attest policy.refusal` in the ledger as the Claude
             SDK hook. A refusal reaches the model as the block message.

  presses   Approve / Dismiss presses on approval questions (callback data
             `cosap:`) are passed on to the chief-of-staff press handler
             (`cos_approvals_poll.py --press`) before Hermes's own button
             handler sees them — owner decision 2026-09-27, "Hermes passes
             presses on". See install_press_forwarder.

Guard failures refuse tool execution. This plugin is a policy check, not an
OS sandbox: arbitrary code with the same filesystem credentials can bypass
it, and deployed runtimes must supply an independent execution boundary.

"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

MARK_START = "<!-- datacore:principal (generated — edits are overwritten) -->"
MARK_END = "<!-- /datacore:principal -->"

# `EventLog(space_dir=..., actor='winston')`, `EventLog(dir, "winston")`,
# `--actor winston`, `DATACORE_ACTOR=winston` — the shapes a shell or python
# call actually takes. Anchored on the ledger API so ordinary prose about a
# principal ("ask winston to review") is never mistaken for a write.
# `actor=` ANYWHERE in a ledger-context call, not just before the first ')'.
# The first version anchored on `EventLog\([^)]*?actor=` and missed the exact
# shape the incident took — `EventLog(space_dir=Path('~/Data/2-plur'),
# actor='winston')` — because Path(...) closes a paren first. The
# _LEDGER_CONTEXT gate is what keeps prose out, so this can be permissive.
_EVENTLOG_KW = re.compile(r"\bactor\s*=\s*['\"]([A-Za-z0-9_-]+)['\"]")
_EVENTLOG_POS = re.compile(r"EventLog\s*\(\s*[^,)]+,\s*['\"]([A-Za-z0-9_-]+)['\"]", re.S)
_ACTOR_FLAG = re.compile(r"--actor[= ]+['\"]?([A-Za-z0-9_-]+)")
_ACTOR_ENV = re.compile(r"DATACORE_ACTOR=['\"]?([A-Za-z0-9_-]+)")
_LEDGER_CONTEXT = re.compile(r"EventLog|ledger|\.datacore/events|append\s*\(\s*['\"]item\.")


def _root() -> Path:
    return Path(os.environ.get("DATACORE_ROOT") or (Path.home() / "Data"))


# These modules carry identity, authorization and data-preservation decisions.
# One interpreter must not combine them from different installed releases.
# The old ledger package (ledger/) was deleted on 13 December 2026: requiring it made every updated machine refuse
# every Hermes tool call ("Datacore identity unresolved"). A core missing any of these files still refuses.
_CORE_MODULES = frozenset({"actor_identity", "tool_policy", "yaml_safety",
                           "file_utils", "process_run", "spaces"})
_CORE_FILES = tuple(name + ".py" for name in sorted(_CORE_MODULES))


def lib_candidates() -> list[Path]:
    """Bind bundled plugins to their code, independently of the selected data.

    An explicit administrator binding is exclusive, including when invalid.
    Legacy standalone copies may still discover a complete data/runner checkout;
    managed deployments must supply DATACORE_LIB for those copies.
    """
    if "DATACORE_LIB" in os.environ:
        override = os.environ["DATACORE_LIB"]
        if not override or "\0" in override:
            return []
        path = Path(override)
        if not path.is_absolute() or ".." in path.parts:
            return []
        return [path]
    source = Path(__file__).resolve()
    if source.parent.name == "hermes_plugin" and source.parent.parent.name == "lib":
        # Return even an incomplete installation. A missing policy file must
        # refuse execution, not select an older copy from writable data.
        return [source.parent.parent]
    return [_root() / ".datacore" / "lib",
            Path.home() / ".datacore" / "v2-runner" / ".datacore" / "lib"]


def _lib() -> bool:
    """Select one complete library; refuse already-loaded code from another."""
    for candidate in lib_candidates():
        try:
            try:
                lib = candidate.resolve(strict=True)
            except FileNotFoundError:
                continue
            if not all((lib / name).is_file() and (lib / name).resolve().is_relative_to(lib)
                       for name in _CORE_FILES):
                continue
            for name, module in list(sys.modules.items()):
                if name.split(".", 1)[0] not in _CORE_MODULES:
                    continue
                origin = getattr(module, "__file__", None)
                if not origin or not Path(origin).resolve().is_relative_to(lib):
                    return False
            # Merely finding the path somewhere in sys.path does not give it
            # precedence over an earlier stale or caller-supplied library.
            sys.path[:] = [str(lib), *(entry for entry in sys.path if entry != str(lib))]
            return True
        except (OSError, ValueError, RuntimeError):
            return False
    return False


_IDENTITY: dict | None = None


def identity(refresh: bool = False) -> dict:
    """{actor, principal, display, role, permission_mode, ok, why}.

    `ok` is False whenever the plugin cannot bind this host to a declared
    principal; the pre-tool gate refuses execution in that state."""
    global _IDENTITY
    if _IDENTITY is not None and not refresh:
        return _IDENTITY
    out = {"actor": "", "principal": "", "display": "", "role": "",
           "permission_mode": "", "ok": False, "why": ""}
    try:
        if not _lib():
            tried = ", ".join(str(p) for p in lib_candidates())
            out["why"] = f"no .datacore/lib found (tried {tried})"
            _IDENTITY = out
            return out
        from actor_identity import principal_of, this_actor  # noqa: PLC0415
        actor = (this_actor() or "").strip().lower()
        name, rec = principal_of(actor)
        out.update(actor=actor, principal=name or "",
                   display=str(rec.get("display") or ""),
                   role=str(rec.get("role") or ""),
                   permission_mode=str(rec.get("permission_mode") or ""))
        if not name:
            out["why"] = f"actor {actor!r} is not a declared principal"
        else:
            out["ok"] = True
    except Exception as exc:  # noqa: BLE001 — unresolved identity fails the tool gate
        out["why"] = f"{type(exc).__name__}: {exc}"
    _IDENTITY = out
    return out


# ---- identity in memory ----------------------------------------------------

def identity_block(ident: dict | None = None) -> str:
    """The block written into Hermes's memory file. Short by design: it is
    injected into every turn, and its job is to make one fact unmissable."""
    d = ident or identity()
    if not d["ok"]:
        return ""
    who = d["display"] or d["principal"]
    role = f", {d['role']}" if d["role"] else ""
    return (
        f"{MARK_START}\n"
        f"## Who I am (Datacore registry, DIP-0044)\n"
        f"I am **{who}**{role} — principal `{d['principal']}`, "
        f"writing as actor `{d['actor']}`.\n"
        f"- My ledger log is `<space>/.datacore/events/{d['actor']}.jsonl`. "
        f"I write NO other principal's log, whatever an older note or skill says.\n"
        f"- Permission mode: `{d['permission_mode'] or 'unset'}`. "
        f"Effects the fleet policy reserves are refused before the call runs.\n"
        f"{MARK_END}"
    )


def memory_file() -> Path:
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    return home / "memories" / "MEMORY.md"


def sync_memory_block(path: Path | None = None, ident: dict | None = None) -> str:
    """Write the identity block into MEMORY.md, replacing any earlier one.

    Idempotent and bounded: the block sits between markers, so a hand-written
    memory around it survives and the file cannot grow a copy per session."""
    block = identity_block(ident)
    if not block:
        return "skipped"
    p = Path(path or memory_file())
    if not _lib():
        return "unwritable: Datacore file transaction library unavailable"
    from file_utils import atomic_write_text, file_lock

    try:
        # Match Hermes MemoryStore._file_lock exactly. The default Datacore
        # .MEMORY.md.lock name would not coordinate with provider writes.
        with file_lock(p, lock_path=p.with_suffix(p.suffix + ".lock")):
            try:
                text = p.read_bytes().decode("utf-8")
            except FileNotFoundError:
                text = ""
            except (OSError, UnicodeError) as exc:
                return f"unreadable: {type(exc).__name__}"
            starts, ends = text.count(MARK_START), text.count(MARK_END)
            if starts or ends:
                if starts != 1 or ends != 1 or text.index(MARK_START) >= text.index(MARK_END):
                    return "unreadable: ambiguous identity markers; source preserved"
                head, _, rest = text.partition(MARK_START)
                _, _, tail = rest.partition(MARK_END)
                new = head + block + tail
                outcome = "unchanged" if new == text else "updated"
            else:
                # Preserve authored bytes, including trailing whitespace.
                new = text + ("\n\n" if text else "") + block + "\n"
                outcome = "added"
            if outcome != "unchanged":
                # Provider writes preserve configured symlinks. Publish via a
                # unique flushed temporary sibling of that same target.
                atomic_write_text(p.resolve(), new)
            return outcome
    except OSError as exc:
        return f"unwritable: {type(exc).__name__}"


def on_session_start(**_kw):
    try:
        outcome = sync_memory_block()
        logger.debug("datacore: identity block %s", outcome)
    except Exception as exc:  # noqa: BLE001
        logger.debug("datacore: identity sync skipped (%s)", exc)
    return None


# ---- authorship gate -------------------------------------------------------

def call_text(tool_name: str, args) -> str:
    try:
        if not _lib():
            return json.dumps(args, default=str) if args else ""
        from tool_policy import call_text as _ct  # noqa: PLC0415
        return _ct(args)
    except Exception:  # noqa: BLE001
        try:
            return json.dumps(args, default=str)
        except Exception:  # noqa: BLE001
            return str(args)


def foreign_actor_write(text: str, ident: dict | None = None) -> str | None:
    """The reason to refuse, or None.

    Refuses only when the named actor belongs to a DIFFERENT declared
    principal. An unknown writer is not refused: it may be a hostname-derived
    log from before DIP-0044, and refusing it would break more than it
    protects."""
    d = ident or identity()
    if not d["ok"] or not text or not _LEDGER_CONTEXT.search(text):
        return None
    try:
        from actor_identity import principal_of  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return None
    for rx in (_EVENTLOG_KW, _EVENTLOG_POS, _ACTOR_FLAG, _ACTOR_ENV):
        for named in rx.findall(text):
            actor = str(named).strip().lower()
            if not actor or actor == d["actor"]:
                continue
            try:
                owner, _ = principal_of(actor)
            except Exception:  # noqa: BLE001
                continue
            if owner and owner != d["principal"]:
                return (
                    f"Refused: this call writes the ledger as actor '{actor}', which belongs to "
                    f"principal '{owner}'. You are '{d['principal']}' and write only as "
                    f"'{d['actor']}' (DIP-0044). A principal's log is its own word; writing "
                    f"another's is a misattribution the fleet verifier reports the next morning. "
                    f"Re-run with actor='{d['actor']}', or ask {owner} to record it."
                )
    return None


# ---- fleet tool policy -----------------------------------------------------

def policy_block(tool_name: str, args) -> str | None:
    """The fleet's tool-effect decision for this call, as a block reason."""
    try:
        if not _lib():
            return "Datacore policy library is unavailable; restore it before executing tools"
        from tool_policy import evaluate_hook  # noqa: PLC0415
        out = evaluate_hook({"tool_name": tool_name, "tool_input": args or {}})
        if not out:
            return None
        spec = (out.get("hookSpecificOutput") or {})
        if spec.get("permissionDecision") not in ("deny", "ask"):
            return None
        return str(spec.get("permissionDecisionReason") or "refused by the Datacore tool policy")
    except Exception as exc:  # noqa: BLE001 — unavailable policy cannot authorize work
        logger.warning("datacore: policy unavailable (%s)", type(exc).__name__)
        return "Datacore policy unavailable; tool execution refused"


# ---- Winston files first (issue #300, 2026-11-07) ---------------------------
#
# The persona rule and the narrowed Telegram toolsets held on 2026-11-06 and not
# on 2026-11-07: the same model, asked for an incident note, set out to research
# it itself (about 25 skill lookups), then asked the owner what had happened, and
# never filed. Two guards, only in the chief of staff's Telegram turns: a routing frame on
# every owner message, and a stop on stalling. Filing and status are never blocked.

_ROUTING: dict[str, dict] = {}
_STALL_LIMIT = 4

# INS-3: the shipped plugin names none of this install's agents. Whom the chief of
# staff files the owner's requests for comes from the registry: `delegation_desk`
# in principals.yaml (assignees: {name: what they take}, example_space), the owner
# from the principal whose decision is final.
_NO_DESK = {"assignees": {}, "owner": "owner", "space": "0-personal", "charter": "Chief of staff"}


def _desk() -> dict:
    """{assignees, owner, space, charter} from the registry; neutral when it has none."""
    out = dict(_NO_DESK)
    try:
        import roster  # noqa: PLC0415
        sec = roster.section("delegation_desk")
        if isinstance(sec.get("assignees"), dict):
            out["assignees"] = {str(k): str(v or "") for k, v in sec["assignees"].items()}
        if sec.get("example_space"):
            out["space"] = str(sec["example_space"])
        out["owner"] = roster.owner() or out["owner"]
        cos = roster.by_role("chief of staff")
        if cos:
            out["charter"] = roster.display(cos)
    except Exception:  # noqa: BLE001 -- no registry: nothing of anyone's is named
        pass
    if out["space"] == _NO_DESK["space"]:
        out["space"] = _a_space() or out["space"]
    return out


def _a_space() -> str | None:
    """A real space to show in an example when the registry names none: the
    system space (install.yaml roles), else the first space under the root."""
    try:
        from spaces import discover_spaces, space_for  # noqa: PLC0415
        root = _root()
        found = space_for("system", root)
        if found:
            return found
        names = sorted(str(e.path.relative_to(root)) for e in discover_spaces(root))
        return names[0] if names else None
    except Exception:  # noqa: BLE001
        return None


def _owner() -> str:
    return _desk()["owner"]


def _either(names) -> str:
    names = list(names)
    if not names:
        return "the agent's principal name"
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]


def _example(desk: dict | None = None) -> str:
    """One filing call, as the model should send it, with this install's names."""
    d = desk if desk is not None else _desk()
    who = next(iter(d["assignees"]), "<agent>")
    return json.dumps({"space": d["space"], "type": "item.create", "payload": {
        "title": "...", "assignee": who, "asked_by": d["owner"], "route": "do",
        "done_when": "...", "check": "..."}})


def routing_frame(desk: dict | None = None) -> str:
    d = desk or _NO_DESK
    return (
        f"[{d['charter']} charter] You orchestrate; you do not do tasks. If this message asks for work, "
        f"your FIRST action is datacore_delegate (space, title, assignee {_either(d['assignees'])}, "
        "done_when, check) and then reply in one line who has it. "
        "Do not research or investigate it yourself, and do not ask the founder for facts the agent "
        "can find. Only if no agent can take it (datacore_who_has_what shows them paused or down) "
        "say so and that you will do it yourself. Status questions: datacore_who_has_what. "
        "An earlier session about the same request is not evidence that filing fails now: "
        "file it in this turn and trust only the reply you get.")


_ROUTING_FRAME = routing_frame()


def stall_text(desk: dict | None = None) -> str:
    d = desk or _NO_DESK
    return ("Stop: you are coordinating, not doing. If the founder asked for work, file it now "
            f"with datacore_delegate (space, title, assignee {_either(d['assignees'])}, done_when, check) "
            "and tell him who has it. The agent finds the facts. "
            "If he asked about status, use datacore_who_has_what.")


def _cos() -> bool:
    """This host's principal is the chief of staff (its registry role)."""
    try:
        return str(identity().get("role") or "").strip().lower() == "chief of staff"
    except Exception:  # noqa: BLE001
        return False


def pre_llm_call(session_id: str = "", turn_id: str = "", platform: str = "", **_kw):
    """Hermes pre_llm_call: the routing frame for the chief of staff's Telegram turns, else None."""
    _ROUTING.pop(session_id, None)
    if platform != "telegram" or not _cos():
        logger.info("datacore: routing frame skipped (platform=%r, session=%s)", platform, session_id)
        return None
    logger.info("datacore: routing frame on (session=%s, turn=%s)", session_id, turn_id)
    _ROUTING[session_id] = {"turn": turn_id, "calls": 0, "routed": False}
    return {"context": routing_frame(_desk())}


def stall_block(tool_name: str, args, session_id: str = "", turn_id: str = "") -> str | None:
    st = _ROUTING.get(session_id)
    if not st or (turn_id and st["turn"] and turn_id != st["turn"]):
        logger.info("datacore: stall guard idle for %s (session=%s known=%s, turn=%s vs %s)",
                    tool_name, session_id, bool(st), turn_id, st and st["turn"])
        return None
    name = str(tool_name or "")
    if name.startswith("datacore_"):
        a = args if isinstance(args, dict) else {}
        inner = a.get("payload") if isinstance(a.get("payload"), dict) else {}
        if name in ("datacore_who_has_what", "datacore_delegate") or (
                name == "datacore_ledger_append"
                and "item.create" in (str(a.get("type", "")), str(inner.get("type", "")))):
            st["routed"] = True
        return None
    if st["routed"]:
        return None
    st["calls"] += 1
    if st["calls"] <= _STALL_LIMIT:
        return None
    return stall_text(_desk())


def delegate_redirect(tool_name: str, args, session_id: str = "", turn_id: str = "") -> str | None:
    """In an owner turn, a request filed with the nested ledger tool goes to the flat one.

    2026-11-09: with datacore_delegate available, Winston still loaded his skill
    and filed with datacore_ledger_append; one run sent 15 calls that arrived
    empty (a quoted check inside nested JSON). Other event types pass."""
    st = _ROUTING.get(session_id)
    if tool_name != "datacore_ledger_append" or not st or (turn_id and st["turn"] and turn_id != st["turn"]):
        return None
    a = args if isinstance(args, dict) else {}
    inner = a.get("payload") if isinstance(a.get("payload"), dict) else {}
    kind = str(a.get("type") or inner.get("type") or "")
    if a and kind and kind != "item.create":
        return None
    return ("File the founder's request with datacore_delegate instead: space, title, assignee "
            f"({_either(_desk()['assignees'])}), done_when and check, each plain text; write check on one line "
            "with single quotes only. datacore_ledger_append is for other event types.")


def pre_tool_call(tool_name: str = "", args=None, session_id: str = "", turn_id: str = "", **_kw):
    """Hermes pre_tool_call: {"action": "block", "message": ...} or None."""
    try:
        if not identity()["ok"]:
            return {"action": "block", "message": "Datacore identity unresolved; restore the principal registry"}
        text = call_text(tool_name, args)
        reason = (foreign_actor_write(text) or policy_block(tool_name, args)
                  or delegate_redirect(tool_name, args, session_id, turn_id)
                  or stall_block(tool_name, args, session_id, turn_id))
        if reason:
            return {"action": "block", "message": reason}
    except Exception as exc:  # noqa: BLE001
        logger.warning("datacore: pre_tool_call failed (%s)", type(exc).__name__)
        return {"action": "block", "message": "Datacore policy check failed; tool execution refused"}
    return None


# ---- tool -------------------------------------------------------------------

WHOAMI_SCHEMA = {
    "type": "function",
    "function": {
        "name": "datacore_whoami",
        "description": ("This agent's Datacore principal and ledger actor, from the fleet "
                        "registry, plus whether the identity and policy guards are in force."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


def whoami_handler(**_kw) -> str:
    d = identity(refresh=True)
    if not d["ok"]:
        return json.dumps({"in_force": False, "why": d["why"] or "identity unresolved",
                           "actor": d["actor"]}, indent=2)
    return json.dumps({"in_force": True, "principal": d["principal"], "actor": d["actor"],
                       "display": d["display"], "role": d["role"],
                       "permission_mode": d["permission_mode"],
                       "ledger_log": f"<space>/.datacore/events/{d['actor']}.jsonl",
                       "root": str(_root())}, indent=2)



# ---- acting through tools, not shell strings -------------------------------
# GAP 1 of the Winston-as-Hermes note. The wrong-actor incident was possible
# because a ledger write was a shell string the model composed: the actor was
# a quoted literal in a prompt, and a skill file supplied the wrong one. These
# tools take no actor at all — the runtime fixes it from the registry — and an
# approval decision is likewise a tool call rather than a command line.

def _cos_questions() -> Path | None:
    for lib in lib_candidates():
        cq = lib / "cos_questions.py"
        if cq.exists():
            return cq
    return None


def _run(argv: list[str], timeout: int = 45) -> tuple[int, str]:
    import subprocess
    try:
        from process_run import run
        r = run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except ImportError:
        return 127, "Canonical process runner is unavailable."
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except OSError as exc:
        return 127, str(exc)


APPROVALS_PENDING_SCHEMA = {
    "type": "function",
    "function": {
        "name": "datacore_approvals_pending",
        "description": ("Approvals waiting on the principal, through the daemon. Use this "
                        "when asked what is pending, or to find the id for a decision "
                        "described in words rather than by id."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

APPROVAL_DECIDE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "datacore_approval_decide",
        "description": ("Approve or dismiss one pending approval, by id. Only ever call this "
                        "for a decision the principal stated explicitly in this conversation; "
                        "never infer one, and never decide on their behalf."),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "The approval id, from datacore_approvals_pending."},
                "decision": {"type": "string", "enum": ["approve", "dismiss"]},
            },
            "required": ["id", "decision"],
        },
    },
}

def ledger_append_schema(desk: dict | None = None) -> dict:
    d = desk or _NO_DESK
    return {
    "type": "function",
    "function": {
        "name": "datacore_ledger_append",
        "description": ("Append one event to a space's ledger. The actor is this agent's own, "
                        "fixed by the runtime — there is no actor argument, and no way to write "
                        "another principal's log."),
        "parameters": {
            "type": "object",
            "properties": {
                "space": {"type": "string", "description": "Discovered space directory relative to the data root, including nested spaces."},
                "type": {"type": "string", "description": "Event type, e.g. item.create, item.update, item.complete."},
                "payload": {"type": "object", "description": (
                    f"Event payload. For item.create: title, assignee ({_either(d['assignees'])}), "
                    "asked_by, route (do), done_when and check; id is generated when left out. "
                    f"Example: {_example(d)}. "
                    "Write check on one line with no backslash ([0-9] not \\d, [[:space:]] not "
                    "\\s): a backslash or line break makes the call arrive empty.")},
            },
            "required": ["space", "type", "payload"],
        },
    },
    }


def delegate_schema(desk: dict | None = None) -> dict:
    d = desk or _NO_DESK
    takes = _either(f"{n} ({what})" if what else n for n, what in d["assignees"].items())
    return {
    "type": "function",
    "function": {
        "name": "datacore_delegate",
        "description": (f"File the founder's request for one agent: {takes}. Every field is "
                        "plain text. The reply names the item id."),
        "parameters": {
            "type": "object",
            "properties": {
                "space": {"type": "string", "description": f"Space folder name, e.g. {d['space']}."},
                "title": {"type": "string", "description": "What is to be done, in one line."},
                "assignee": {"type": "string", "description": f"{_either(d['assignees'])}."},
                "done_when": {"type": "string", "description": "What the finished result is and where it is saved."},
                "check": {"type": "string", "description": (
                    "A shell test, run from the space root, that passes only when the result says "
                    "what done_when requires: at least two greps for required content, or a count "
                    "compared with a number. One line, single quotes only, no double quote and no "
                    "backslash. Example: test -s 1-tracks/ops/note.md && grep -qi 'root cause' "
                    "1-tracks/ops/note.md && test $(grep -c '^- ' 1-tracks/ops/note.md) -ge 2")},
            },
            "required": ["space", "title", "assignee", "done_when", "check"],
        },
    },
    }


LEDGER_APPEND_SCHEMA = ledger_append_schema()
DELEGATE_SCHEMA = delegate_schema()


def delegate_handler(space: str = "", title: str = "", assignee: str = "", done_when: str = "",
                     check: str = "", **_kw) -> str:
    """2026-11-09: nested payload JSON arrived empty in 2 of 5 runs; flat strings are the filing path."""
    payload = {k: v for k, v in (("title", title), ("assignee", assignee), ("done_when", done_when),
                                 ("check", check)) if str(v or "").strip()}
    if not str(space or "").strip() and not payload:
        return ledger_append_handler()  # the empty-call explanation
    return ledger_append_handler(space=space, type="item.create",
                                 payload={**payload, "asked_by": _owner(), "route": "do"})


WHO_HAS_WHAT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "datacore_who_has_what",
        "description": ("Who has what: every open delegated task across all spaces, by assignee "
                        "and status (waiting or working, and for how long). Read only. Use it "
                        "before answering what an agent is doing, and to follow up stuck work."),
        "parameters": {"type": "object", "properties": {}},
    },
}


def who_has_what_handler(**_kw) -> str:
    """Winston path step 3 (owner goal 2026-11-05): the ledger, read across spaces."""
    if not _lib():
        return "Not available: the fleet lib is not on this host."
    try:
        import time as _time  # noqa: PLC0415
        import delegation as D  # noqa: PLC0415
        import delegation_watch as dw  # noqa: PLC0415
        # Spaces switched to delegation.py (fat-loss step 11) are read by it; the old watcher keeps the rest.
        states, now = D.read_all(_root()), _time.time()
        found, new_errors = D.scan(states, now=now, is_person=D._roster_is_person)
        new = D.who_text(D.who(states, now=now, is_person=D._roster_is_person), new_errors,
                         held=[f for f in found if f["kind"] in ("held", "space_held")]) if states else ""
        if not dw.ledger_spaces(_root(), switched=False):
            return new or "Nobody has open delegated work."
        folded, errors = dw.states(_root(), switched=False)
        try:
            paused = dw.pauses(_root())
        except Exception:  # noqa: BLE001 -- the pause line never hides the list
            paused = {}
        old = dw.who_text(dw.who_has_what(folded, now_ms=int(_time.time() * 1000)), errors, pauses=paused)
        return f"{new}\n{old}" if new else old
    except Exception as exc:  # noqa: BLE001
        return f"Could not read the ledgers ({type(exc).__name__}: {exc})."


def approvals_pending_handler(**_kw) -> str:
    cq = _cos_questions()
    if cq is None:
        return "Approvals are not available on this host (no cos_questions.py in the fleet lib)."
    rc, out = _run([sys.executable, str(cq), "pending"])
    return out or f"no output (rc={rc})"


def approval_decide_handler(id: str = "", decision: str = "", **_kw) -> str:  # noqa: A002
    ident = identity()
    if not ident["ok"]:
        return "Refused: this host has no declared principal, so a decision cannot be attributed."
    if decision not in ("approve", "dismiss"):
        return "Refused: decision must be 'approve' or 'dismiss'."
    if not id.strip():
        return "Refused: an approval id is required — list them with datacore_approvals_pending."
    cq = _cos_questions()
    if cq is None:
        return "Approvals are not available on this host (no cos_questions.py in the fleet lib)."
    # Model-produced arguments do not prove a human decision. In particular,
    # never manufacture a .telegram identity for an agent-initiated action.
    return "Refused: decisions require the authenticated human approval interface; this agent may only list proposals."



# 2026-11-07 dry runs of Winston on a real request: the model put every field
# beside `type` and `space` (no `payload`), or nested `type` and `space` inside
# `payload`, was refused, and gave up. Both shapes mean one thing; accept them.
_ENVELOPE = ("type", "space", "payload")


def _unwrap_events(payload, kw):
    """2026-11-08 dry run: the model sent {"events": [ {...} ]}; the item filed had no
    title or assignee at the top and no dispatcher would ever see it. One wrapped
    event is that event; several are refused (one call files one event)."""
    for holder in (kw, payload if isinstance(payload, dict) else {}):
        evs = holder.get("events")
        if not isinstance(evs, list):
            continue
        if len(evs) != 1 or not isinstance(evs[0], dict):
            return None, None, "file one event per call, e.g. " + _example()
        inner = dict(evs[0])
        body = dict(inner["payload"]) if isinstance(inner.get("payload"), dict) else \
            {k: v for k, v in inner.items() if k not in _ENVELOPE}
        # type/space travel inside the body; _normalise_filing lifts them out.
        body.update({k: inner[k] for k in ("type", "space") if k in inner})
        if holder is kw:
            kw = {k: v for k, v in kw.items() if k != "events"}
            return body, kw, None
        return {**{k: v for k, v in payload.items() if k != "events"}, **body}, kw, None
    return payload, kw, None


def _space_from_text(payload, root, known):
    """With no space given, the one space named in done_when, title or check.

    A given space is never rewritten: a non-canonical spelling is refused
    (an alias or a path is not a route to another space's ledger)."""
    names = {str(p.relative_to(root)) for p in known}
    text = " ".join(str(payload.get(k) or "") for k in ("done_when", "title", "check"))
    hits = {n for n in names if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text)}
    return hits.pop() if len(hits) == 1 else ""


def _normalise_filing(space, payload, kw):
    kw = dict(kw)
    extra = {k: v for k, v in kw.items() if k not in _ENVELOPE and k != "actor"}
    p = dict(payload) if isinstance(payload, dict) else {}
    if extra and not p:
        p = extra
        for k in extra:
            kw.pop(k, None)
    for k in ("type", "space"):
        if k in p:
            v = p.pop(k)
            if k == "type" and not kw.get("type"):
                kw["type"] = v
            if k == "space" and not space:
                space = v
    return space, (p or payload), kw


def _new_item_id(payload) -> str:
    """An item.create without `id` is skipped by the fold: filed and never seen."""
    import secrets  # noqa: PLC0415
    import time as _t  # noqa: PLC0415
    words = re.findall(r"[a-z0-9]+", str(payload.get("title") or "item").lower())
    return "-".join(words[:6] or ["item"]) + _t.strftime("-%Y%m%d-") + secrets.token_hex(2)


def _publish_soon(space_dir) -> None:
    """Send a new filing out now, in the background; never blocks or raises.

    2026-11-08: the filing waited for Winston's next scheduled converge (up to
    15 minutes) before any agent could see it, which alone could use up the
    owner's 15-minute pickup bar (AGT-14)."""
    try:
        import subprocess  # noqa: PLC0415
        transport = Path(sys.path[0]) / "ledger_transport.py"
        if not transport.is_file():
            return
        subprocess.Popen(["python3", str(transport), "converge", "--space", str(space_dir)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:  # noqa: BLE001 -- the scheduled converge still publishes it
        pass


def ledger_append_handler(space: str = "", payload=None, **kw) -> str:
    # The event type arrives as `type` (the schema's property name). It is read
    # from kwargs rather than taken as a parameter, because binding the name
    # `type` would shadow the builtin used in the error paths below.
    ident = identity()
    if not ident["ok"]:
        return "Refused: this host has no declared principal, so it cannot write a ledger."
    if not _lib():
        return "Refused: the fleet lib is not on this host."
    try:
        import taskledger  # noqa: PLC0415
        from spaces import discover_spaces  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        return f"Refused: the ledger library did not import ({type(exc).__name__})."
    if not str(space or "").strip() and not payload and not {k: v for k, v in kw.items() if v}:
        # Hermes replaces tool-call JSON that does not parse with {} (2026-11-09:
        # five such calls in a row each got "'' is not a declared event type").
        return ("Refused: nothing was filed; your call arrived with no arguments because its JSON "
                "did not parse. The usual cause is a backslash (\\d, \\s, \\.) or a line break "
                "inside check. Write the check on one line without any backslash: [0-9] instead of "
                "\\d, [[:space:]] instead of \\s, grep -F for literal text. Then send it again: "
                + _example())
    payload, kw, why = _unwrap_events(payload, kw)
    if why:
        return f"Refused: nothing was filed; {why}"
    space, payload, kw = _normalise_filing(space, payload, kw)
    etype = str(kw.get("type") or "").strip()
    if not etype and isinstance(payload, dict):
        # The type under another common name (2026-11-08: ten refusals in a row).
        for alias in ("event_type", "event", "kind"):
            if str(payload.get(alias) or "").startswith("item."):
                payload = dict(payload)
                etype = str(payload.pop(alias))
                break
    if not etype and isinstance(payload, dict) and any(
            payload.get(k) for k in ("assignee", "asked_by", "route", "done_when")):
        etype = "item.create"  # a delegation-shaped payload with no type
    if etype != "item.create":  # the task ledger (DIP-0034): a delegation is the one thing filed here
        return (f"Refused: {etype!r} is not a declared event type here: only a delegation (item.create) can be "
                f"filed; change a task with the task tools. To delegate, file: {_example()}")
    if not isinstance(payload, dict) or not payload:
        return f"Refused: payload must be a non-empty object, e.g. {_example()}"
    try:
        _r = _root().resolve(strict=True)
        _known = [e.path for e in discover_spaces(_r, reject_aliases=True, reject_invalid=True)]
        if not str(space or "").strip() and isinstance(payload, dict):
            space = _space_from_text(payload, _r, _known)
    except Exception:  # noqa: BLE001 -- the checks below still judge the raw value
        pass
    if not space:
        return f"Refused: nothing was filed; say which space, e.g. {_example()}"
    if (not isinstance(space, str) or not space or "\0" in space
            or Path(space).is_absolute() or ".." in Path(space).parts
            or str(Path(space)) != space or space == "."):
        return ("Refused: nothing was filed; space must be exactly a space folder name relative to "
                f"the data root, with no path inside it, e.g. {_example()}")
    try:
        root = _root().resolve(strict=True)
        space_dir = root / space
        # Resolve through the same discovery rules used by other automated
        # writers. Metadata directories alone are not space identity; aliases
        # must not provide another route to a canonical space's ledger.
        known = discover_spaces(root, reject_aliases=True, reject_invalid=True)
        if (space_dir.resolve(strict=True) != space_dir
                or space_dir not in {entry.path for entry in known}
                or not (space_dir / ".datacore").is_dir()):
            return f"Refused: directory is not a space under the configured data root. Use the space folder name, e.g. {_example()}"
    except (OSError, RuntimeError, ValueError):
        return f"Refused: directory is not a space under the configured data root, or discovery is invalid. Use the space folder name, e.g. {_example()}"
    if etype == "item.create" and (payload.get("asked_by") or payload.get("route")):
        # A delegation with no title or assignee is filed and never picked up.
        gone = [k for k in ("title", "assignee") if not str(payload.get(k) or "").strip()]
        if gone:
            return (f"Refused: nothing was filed; the item has no {' or '.join(gone)}, so no agent "
                    f"would pick it up. File: {_example()}")
    if etype == "item.create" and not str(payload.get("id") or "").strip():
        payload = {**payload, "id": _new_item_id(payload)}
    try:
        import delegation as _D  # noqa: PLC0415
        door = _D.on(space_dir)
    except Exception:  # noqa: BLE001 -- the old checks below still run
        door = False
    if etype == "item.create" and door:
        # A space switched to delegation.py (fat-loss step 11): its filing door judges the delegation, and the id
        # is ours, never the model's (an id that is not text, or one already used, broke or hid the task).
        payload = {**payload, "id": _new_item_id(payload)}
        if payload.get("check"):
            payload = {**payload, "check": _D.clean_check(payload["check"])}
        why = _D.filing_problem(space_dir, payload, **_D.filing_defaults())
        if why:
            return f"Refused: {why}" if why.startswith("nothing") else f"Refused: nothing was filed. {why}"
    if etype == "item.create" and not door:
        # Winston path step 4 (2026-11-05): a delegation is filed only where the
        # assignee's dispatcher listens, or it waits forever (AGT-12's wrong space).
        try:
            from delegation_watch import listening_problem  # noqa: PLC0415
            why = listening_problem(space_dir, payload)
        except Exception:  # noqa: BLE001 -- the check never blocks on its own failure
            why = None
        if why:
            return f"Refused: {why}"
        # Issue #298 (2026-11-07): the check on an owner's request must test what
        # the result says. The persona rule alone did not hold.
        try:
            from delegation_watch import check_problem, clean_check  # noqa: PLC0415
            if payload.get("check"):
                payload = {**payload, "check": clean_check(payload["check"])}
            why = check_problem(payload)
        except Exception:  # noqa: BLE001 -- the check never blocks on its own failure
            why = None
        if why:
            return f"Refused: nothing was filed. {why[0].upper() + why[1:]} Fix the check and file it again."
    if not taskledger.switched(space_dir):
        return (f"Refused: nothing was filed; {space} is not on the task ledger, so no runner would pick the "
                f"delegation up. File it in a space on the task ledger, e.g. {_example()}")
    # A delegation is a create in the task ledger, under this host's writer.
    try:
        # What a delegation may carry (review B5): never approval, keys, links or run bookkeeping from the model.
        allowed = ("title", "assignee", "check", "done_when", "asked_by", "route", "body", "scheduled",
                   "deadline", "tags", "priority", "runner", "spec", "requested_by", "hops")
        data = {k: v for k, v in payload.items() if k in allowed and v not in (None, "")}
        data.setdefault("state", "TODO")
        if data.get("done_when"):
            data["properties"] = {**(data.get("properties") or {}), "DONE_WHEN": data.pop("done_when")}
        led = taskledger.Ledger(space_dir, taskledger.writer_here(ident["actor"]))
        ev = led.append("create", payload["id"], taskledger.dates(data))
    except Exception as exc:  # noqa: BLE001
        return f"Ledger append failed: {type(exc).__name__}: {exc}"
    _publish_soon(space_dir)
    done = f"appended item.create to {space} as {led.writer} (n={ev['n']}) item id {payload['id']}"
    # Issue #296 (2026-11-06): "Tris has it" was said while Tris's claiming
    # was paused for lack of credit. Filed regardless; the reply says so.
    try:
        import delegation_watch as dw  # noqa: PLC0415
        who = payload.get("assignee") or payload.get("runner")
        p = dw.pauses(root).get(who) if who else None
        if p:
            done += (f"\nNOTE: {dw.pause_text(who, p)} Tell the founder it is filed for "
                     f"{dw._person(who)} but cannot start until then; do not say "
                     f"{dw._person(who)} has it.")
    except Exception:  # noqa: BLE001 -- the note never fails a filing
        pass
    return done

# ── Approval button presses (owner decision 2026-09-27) ─────────────────────
#
# The gateway is the bot's one getUpdates consumer, and Hermes's Telegram
# adapter dispatches callback data by prefix: `cosap:` (the chief-of-staff
# Approve / Dismiss buttons) matched none of its prefixes and was dropped
# unanswered — the button spun and the approval never moved. Hermes has no
# plugin API for Telegram callbacks (it has one for Slack actions), so the
# forwarder attaches where the adapter registers its callback handler with
# python-telegram-bot: every CallbackQueryHandler added to an Application gets
# its callback wrapped, `cosap:` data goes to the press handler, and anything
# else reaches Hermes's handler unchanged.
#
# The press handler decides, authorises (only the principal), answers the
# button, rewrites the message and alerts decision errors to The Firm group.
# This side adds nothing to that: it answers the button only when the handler
# could not (so it stops spinning, with the typed reply as the way out) and
# alerts the group through the same cos_alert.sh. Never a 1:1 message.

COSAP_PREFIX = "cosap:"
PRESS_HANDLER = "cos_approvals_poll.py"


def _fleet_script(name: str) -> Path | None:
    for lib in lib_candidates():
        path = lib / name
        if path.is_file():
            return path
    return None


def callback_payload(query) -> dict:
    """A python-telegram-bot CallbackQuery as the Bot API dict the handler reads."""
    msg = getattr(query, "message", None)
    chat = getattr(msg, "chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        chat_id = getattr(msg, "chat_id", None)
    out = {"id": str(getattr(query, "id", "") or ""),
           "data": getattr(query, "data", None),
           "from": {"id": getattr(getattr(query, "from_user", None), "id", None)}}
    if msg is not None:
        out["message"] = {"message_id": getattr(msg, "message_id", None),
                          "chat": {"id": chat_id},
                          "text": getattr(msg, "text", None) or ""}
    return out


def run_press(payload: dict, timeout: int = 60) -> dict:
    """Hand one press to `cos_approvals_poll.py --press` -> its JSON verdict.

    {"outcome": decided|already|missing|unauthorised|ignored|error,
     "answered": whether the handler answered the button}. Anything that is
    not the handler's own verdict is an unanswered error."""
    script = _fleet_script(PRESS_HANDLER)
    if script is None:
        return {"outcome": "error", "answered": False,
                "why": f"{PRESS_HANDLER} is not in the fleet lib on this host"}
    import subprocess  # noqa: PLC0415
    argv = [sys.executable, str(script), "--press"]
    try:
        try:
            from process_run import run  # noqa: PLC0415
        except ImportError:
            run = subprocess.run
        r = run(argv, input=json.dumps(payload), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"outcome": "error", "answered": False, "why": f"timed out after {timeout}s"}
    except (OSError, ValueError, RuntimeError) as exc:
        return {"outcome": "error", "answered": False, "why": f"{type(exc).__name__}: {exc}"}
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            verdict = json.loads(line)
        except ValueError:
            continue
        if isinstance(verdict, dict) and "outcome" in verdict:
            verdict.setdefault("answered", False)
            if r.stderr:
                verdict.setdefault("log", r.stderr.strip()[-400:])
            return verdict
    return {"outcome": "error", "answered": False,
            "why": f"rc={r.returncode}: {((r.stderr or '') + (r.stdout or '')).strip()[-200:]}"}


def alert_group(text: str) -> None:
    """The fleet's operational alert: The Firm group, posted by Winston's bot."""
    script = _fleet_script("cos_alert.sh")
    if script is None:
        logger.error("datacore: approvals alert not sent (no cos_alert.sh): %s", text)
        return
    import subprocess  # noqa: PLC0415
    try:
        subprocess.run([str(script), text], timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (subprocess.SubprocessError, OSError) as exc:
        logger.error("datacore: cos_alert.sh failed (%s): %s", exc, text)


async def forward_press(query) -> str:
    """Pass one `cosap:` press on. Never raises: the gateway must outlive it."""
    import asyncio  # noqa: PLC0415
    data = str(getattr(query, "data", "") or "")
    rid = data.rsplit(":", 1)[-1][:36]
    who = getattr(getattr(query, "from_user", None), "id", "?")
    try:
        verdict = await asyncio.to_thread(run_press, callback_payload(query))
    except Exception as exc:  # noqa: BLE001
        verdict = {"outcome": "error", "answered": False, "why": f"{type(exc).__name__}: {exc}"}
    outcome = str(verdict.get("outcome", "error"))
    if verdict.get("log"):
        logger.info("datacore: press handler said: %s", verdict["log"])
    if outcome == "unauthorised":
        logger.warning("datacore: approval press on %s refused — from %s, not the principal", rid, who)
    else:
        logger.info("datacore: approval press on %s from %s -> %s", rid, who, outcome)
    if outcome == "error" and not verdict.get("answered"):
        try:
            await query.answer(text=(f"Could not record this press. Reply approve {rid} "
                                     f"or dismiss {rid} instead.")[:200])
        except Exception as exc:  # noqa: BLE001
            logger.warning("datacore: could not answer the press: %s", exc)
        alert_group(f"approvals: a Telegram button press on {rid[:8]} did not reach the "
                    f"decision ({str(verdict.get('why', ''))[:160]}). The approval is still "
                    f"pending; the typed reply works.")
    elif outcome == "ignored" and not verdict.get("answered"):
        try:
            await query.answer()
        except Exception:  # noqa: BLE001
            pass
    return outcome


def wrap_callback(original):
    """`cosap:` presses to forward_press; every other button to `original`."""
    if getattr(original, "_datacore_press_forwarder", False):
        return original

    async def callback(update, context):
        query = getattr(update, "callback_query", None)
        data = getattr(query, "data", None)
        if isinstance(data, str) and data.startswith(COSAP_PREFIX):
            try:
                await forward_press(query)
            except Exception:  # noqa: BLE001 — forward_press never raises; belt and braces
                logger.exception("datacore: approval press forwarding failed")
            return None
        return await original(update, context)

    callback._datacore_press_forwarder = True
    callback.__wrapped__ = original
    return callback


def install_press_forwarder(tx=None) -> bool:
    """Wrap python-telegram-bot's Application.add_handler so every callback-query
    handler the gateway adds forwards `cosap:` presses. Installed at plugin
    registration, which the gateway runs before any adapter connects; the
    Telegram adapter itself loads lazily, so its class is not patched."""
    if tx is None:
        try:
            import telegram.ext as tx  # noqa: PLC0415
        except Exception:  # noqa: BLE001 — no Telegram on this host: nothing to forward
            return False
    app_cls = getattr(tx, "Application", None)
    cqh = getattr(tx, "CallbackQueryHandler", None)
    if app_cls is None or cqh is None:
        return False
    current = app_cls.add_handler
    if getattr(current, "_datacore_press_forwarder", False):
        return True

    def add_handler(self, handler, *args, **kwargs):
        if isinstance(handler, cqh):
            try:
                handler.callback = wrap_callback(handler.callback)
            except Exception as exc:  # noqa: BLE001 — never block Hermes's own handler
                logger.warning("datacore: could not attach the approval press forwarder: %s", exc)
        return current(self, handler, *args, **kwargs)

    add_handler._datacore_press_forwarder = True
    add_handler.__wrapped__ = current
    app_cls.add_handler = add_handler
    return True


#: What Hermes passes beside a tool's arguments; never a tool argument itself.
_HERMES_RUNTIME_KEYS = frozenset({"task_id", "session_id", "turn_id", "platform", "user_task",
                                  "parent_agent", "tool_call_id", "context"})


def _from_hermes(handler):
    """Hermes calls a tool as handler(args_dict, **kwargs) (tools/registry.py
    dispatch); the handlers here take the tool's arguments as keywords.

    2026-11-28: Winston's datacore_delegate and datacore_ledger_append calls
    arrived with every field empty. Only a ready-made dict was accepted; a JSON
    string, or the arguments as keywords, became {} without a word. Accept all
    three, and keep Hermes's own runtime keys out of the arguments."""
    def call(args=None, **runtime):
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except ValueError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        extra = {k: v for k, v in runtime.items() if k not in _HERMES_RUNTIME_KEYS}
        return handler(**{**extra, **args})
    call.__wrapped__ = handler
    return call


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", pre_tool_call)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("on_session_start", on_session_start)
    desk = _desk()  # this install's assignees and owner, named in the tool schemas (INS-3)
    for name, schema, handler, desc, emoji in (
        ("datacore_whoami", WHOAMI_SCHEMA, whoami_handler,
         "This agent's Datacore principal, actor and guard state.", "🪪"),
        ("datacore_approvals_pending", APPROVALS_PENDING_SCHEMA, approvals_pending_handler,
         "Approvals waiting on the principal.", "📋"),
        ("datacore_approval_decide", APPROVAL_DECIDE_SCHEMA, approval_decide_handler,
         "Approve or dismiss one approval the principal decided explicitly.", "✅"),
        ("datacore_ledger_append", ledger_append_schema(desk), ledger_append_handler,
         "Append an event to a space ledger as this agent's own actor.", "📒"),
        ("datacore_delegate", delegate_schema(desk), delegate_handler,
         "File the founder's request for one agent (flat fields).", "📨"),
        ("datacore_who_has_what", WHO_HAS_WHAT_SCHEMA, who_has_what_handler,
         "Who has what: open delegated work across spaces, by assignee and status.", "🗂️"),
    ):
        try:
            # Hermes wraps the schema itself ({"type": "function", "function":
            # {**schema, "name": ...}}, tools/registry.get_definitions). Handing
            # it the wrapped form nested the envelope, the model saw no
            # parameters, and every delegation arrived empty (2026-11-28).
            bare = schema.get("function", schema) if schema.get("type") == "function" else schema
            ctx.register_tool(name=name, toolset="datacore", schema=bare,
                              handler=_from_hermes(handler), description=desc, emoji=emoji)
        except Exception as exc:  # noqa: BLE001 — hooks matter more than any tool
            logger.warning("datacore: could not register %s (%s)", name, exc)
    try:
        if install_press_forwarder():
            logger.info("datacore plugin: approval button presses (cosap:) are passed on")
    except Exception as exc:  # noqa: BLE001 — hooks matter more than the forwarder
        logger.warning("datacore: approval press forwarder not installed (%s)", exc)
    d = identity()
    logger.info("datacore plugin: %s",
                f"{d['principal']} as {d['actor']} — guards in force" if d["ok"]
                else f"identity unavailable; tools refused ({d['why']})")
