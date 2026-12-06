#!/usr/bin/env python3
"""org_workspace_adapter.py — CLI adapter wrapping org-workspace for GTD MCP tools.

Replaces org_parser.py as the backend for .datacore/modules/gtd/tools/index.js.
All commands output JSON to stdout.

Usage:
    python3 org_workspace_adapter.py <command> [options]

Commands:
    count       Count active tasks in an org file
    list        List tasks with optional filters
    add         Add a new task to a file
    complete    Mark a task DONE by title or ID
    agenda      List tasks scheduled within N days
    deadlines   List tasks with deadlines within N days
    archive-done Archive terminal-state tasks older than N days
    project-health Analyze project health (stuck, empty, etc.)
    effort-summary Aggregate effort estimates by focus area
    duplicates  Find near-duplicate task titles
    ensure-ids  Add :ID: properties to tasks that lack them
    write-clock Write a CLOCK entry to a task's LOGBOOK
"""

from __future__ import annotations
import os as _os

import argparse
import json
import subprocess
import uuid
import sys
import sys as _sys
import socket as _socket
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tag_utils import sanitize_org_tags  # noqa: E402
from org_transaction import SafeOrgWorkspace, delete_file, new_org_id, serialized, watch_file, write_org_text


def _load_ws(*paths: str, state_config=None):
    """Load an OrgWorkspace from one or more file paths."""
    ws = SafeOrgWorkspace(state_config=state_config)
    for p in paths:
        path = Path(p).resolve()
        if path.exists():
            ws.load(path)
    return ws


def _node_to_dict(node) -> dict:
    """Convert a NodeView to a JSON-serializable dict."""
    from org_workspace.query import _to_date
    from org_workspace._compat import get_multiline_property
    sched = _to_date(node.scheduled)
    deadline = _to_date(node.deadline)
    closed = _to_date(node.closed)
    return {
        "id": node.id(),
        "heading": node.heading,
        "state": node.todo,
        "priority": node.priority,
        "tags": sorted(node.tags),
        "level": node.level,
        "path": str(node.path),
        "scheduled": sched.isoformat() if sched else None,
        "deadline": deadline.isoformat() if deadline else None,
        "closed": closed.isoformat() if closed else None,
        # Use get_multiline_property so "|"-continuation values are expanded to
        # their full text. dict(node.properties) returns just "|" for multiline
        # properties and is unusable for any consumer of BOOTSTRAP or KEY_FILES.
        "properties": {
            k: (get_multiline_property(node.node, k) or v)
            for k, v in node.properties.items()
        },
    }


# ---------------------------------------------------------------------------
# count
# ---------------------------------------------------------------------------

def cmd_count(args):
    """Count active (non-terminal) tasks in one or more files.

    `--top-level` counts CAPTURES rather than headings, and for an inbox that
    is the number that means something. A GTD capture is one top-level entry;
    its sub-headings are part of it, not separate items to triage.

    Measured on 0-personal/org/inbox.org, 2026-08-31: 969 headings, 637 of
    them active — but only 57 top-level entries, 43 of those open, and 45 of
    the 57 have no children at all. Nearly every heading is a child of a dozen
    malformed containers, one of which holds 316.

    That gap is why inbox triage deadlocked. cos_inbox.sh asks an agent to
    process the inbox; the agent reads a count in the hundreds, correctly
    judges the blast radius unacceptable, and declines. It has declined every
    night for months, so the pile never shrinks and the next run sees the same
    number. The refusal was right; the number was wrong.

    The inbox SECTION counts as the top level. The real layout keeps captures
    as `** TODO` under a stateless `* Inbox` heading (every team space, and
    most of 0-personal); counting only level-1 headings made those inboxes
    read as empty, so the morning run skipped them (promise INB-1). A direct
    child of a stateless level-1 heading titled "Inbox" is a capture too.
    """
    ws = _load_ws(*args.files)
    count = 0
    terminal = ws.state_config.terminal_states
    for node in ws.all_nodes():
        if getattr(args, "top_level", False) and not _is_capture(node):
            continue
        if node.todo and node.todo not in terminal:
            count += 1
        elif (getattr(args, "top_level", False) and not node.todo and node.level == 1
              and not list(node.children) and (node.heading or "").strip().lower() != "inbox"
              and "[NEEDS_REVIEW]" not in (node.heading or "")):
            # A stateless top-level heading with nothing under it: a bare
            # capture, or a group heading whose last child has left (which the
            # processor removes). Uncounted, a space holding only that read 0
            # and was never processed (5-plur, 2026-10-03; INB-8).
            count += 1
    return {"count": count, "files": args.files,
            "unit": "top-level captures" if getattr(args, "top_level", False)
                    else "headings"}


def _is_capture(node) -> bool:
    """A top-level entry, or a direct child of the stateless `* Inbox` section."""
    if node.level == 1:
        return True
    parent = node.parent if node.level == 2 else None
    return bool(parent is not None and not parent.todo
                and (parent.heading or "").strip().lower() == "inbox")


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

def cmd_list(args):
    """List tasks from a file with optional state/tag/limit filters."""
    ws = _load_ws(args.file)
    states = [s.strip() for s in args.states.split(",")] if args.states else None
    tags = [t.strip().strip(":") for t in args.tags.split(",")] if args.tags else None

    results = []
    for node in ws.all_nodes():
        if states and node.todo not in states:
            continue
        if tags:
            node_tags = {t.strip(":") for t in node.tags}
            if not any(t in node_tags for t in tags):
                continue
        results.append(_node_to_dict(node))
        if args.limit and len(results) >= args.limit:
            break

    return {"count": len(results), "tasks": results}


# ---------------------------------------------------------------------------
# add
# ---------------------------------------------------------------------------


# ---- v2: the ledger write path (DIP-0046 C4b) ------------------------------
#
# BOTH the MCP (1.6.0) and the CLI (1.3.1) shell out to this script, and
# NEITHER knows the ledger exists. So every task an agent created reached the
# ledger only via the nightly sweep, which imports as `genesis` — 1,816 of
# 2,034 item.create events say `genesis`, meaning the ledger cannot answer who
# created 89% of its own items. It also meant a write could sit un-ingested for
# a day.
#
# Putting the emit HERE upgrades both connectors at once, with no npm release
# and nothing for an agent to update. The alternative — a v2 MCP and a v2 CLI,
# published, then rolled out to five machines — is the same behaviour behind
# two release cycles and a fleet upgrade.
#
# NEVER fails the caller. A task written to org but not recorded is still a
# task; turning an observability gap into a write failure is the worse trade,
# and this runs inside an agent's tool call where an exception is a broken tool.
def _assignee_from_tags(file_path, tags):
    """Resolve `:AI:venture:<role>:` to the actor who fills that role, or None.

    Cadence tasks are tagged by ROLE (`:AI:venture:cio:`), never by actor, so
    without this every cadence task lands unaddressed -- and an unaddressed
    item is claimable by anyone. That is not theoretical: item 929eb69d6b was
    claimed AND completed by both winston and miles, two models, two costs,
    one task, and the answers agreed, which is the hardest kind of duplication
    to notice. `ledger_claim.py` already declines work addressed to someone
    else; it just needs to be told who that is.

    The map is DATA, not code: each role in the space's `venture.yaml` names
    its own `actor`. A hardcoded role->actor table here would be a second
    roster to drift out of sync with the first, and this installation has
    already paid for that once -- three persona files disagreed with
    ROSTER.md about who the Chief of Staff was.

    Silent None on every failure is deliberate. This decorates an item; it must
    never be the reason a task fails to reach the ledger at all. A role with no
    `actor:` key (every venture except the Firm today) simply keeps the old
    first-come behaviour.
    """
    if not tags:
        return None
    try:
        import yaml  # lazy: this adapter must import on hosts without pyyaml
        for parent in Path(file_path).resolve().parents:
            vy = parent / "venture.yaml"
            if vy.is_file():
                roles = (yaml.safe_load(vy.read_text()) or {}).get("roles") or {}
                for tag in tags:
                    role = roles.get(tag)
                    if isinstance(role, dict) and role.get("actor"):
                        return str(role["actor"]).strip().lower() or None
                return None
    except Exception:
        return None
    return None


# DIP-0009 v2.0 ruling 5: DONE and CANCELLED both dismiss (CANCELLED as
# `dropped`); DEFERRED is closed-but-wakeable and never dismisses.
_DISMISS_KIND = {"DONE": "done", "CANCELLED": "dropped"}


#: DIP-0009 v2.0 "Valid transitions" table, plus DEFERRED→CANCELLED (owner
#: decision G2, 2026-09-23: dropping a benched task need not wake it first).
#: org-workspace's `can_transition` is looser (any non-terminal state to any
#: other state), and callers rely on some of that looseness
#: (`gtd_decision_board` sends REVIEW→TODO, `delegation_gate` REVIEW→DEFERRED).
#: Decision G1 is WARN ONLY: a move outside this table is reported and then
#: performed exactly as before. Model: DatacoreSpec/GtdState.lean section 5.
DIP0009_V2_TRANSITIONS = {
    "TODO": frozenset({"NEXT", "WAITING", "REVIEW", "DONE", "DEFERRED", "CANCELLED"}),
    "NEXT": frozenset({"TODO", "WAITING", "REVIEW", "DONE", "DEFERRED", "CANCELLED"}),
    "WAITING": frozenset({"TODO", "NEXT", "REVIEW", "DONE", "DEFERRED", "CANCELLED"}),
    "REVIEW": frozenset({"DONE", "NEXT", "DEFERRED", "CANCELLED"}),
    "DEFERRED": frozenset({"TODO", "CANCELLED"}),
}


def dip0009_allows(from_state, to_state) -> bool:
    """True iff `from_state → to_state` is in the adapter's DIP-0009 relation."""
    return to_state in DIP0009_V2_TRANSITIONS.get(from_state or "", frozenset())


def _transition_warning(node, to_state):
    """A warning string when the requested move is outside DIP-0009, else None.

    A request for the state the task already holds is not a move (org-workspace
    treats it as a no-op), so it never warns. The warning goes to stderr, where
    the adapter's diagnostics go, and is returned for the JSON `warnings` list.
    Nothing is refused: decision G1 is warn only.
    """
    from_state = node.todo
    if from_state == to_state or dip0009_allows(from_state, to_state):
        return None
    msg = (f"transition {from_state}→{to_state} is not in the DIP-0009 v2.0 table "
           f"(task {node.id() or node.heading!r}); performing it anyway")
    print(f"org_workspace_adapter: WARNING: {msg}", file=_sys.stderr)
    return msg


def _generated_target(file_path) -> bool:
    """True when `_ledger_emit` reconciles by diff (`sync_generated`), not by append.

    In a Phase 1 space the generated next_actions.org is a projection, and an
    update/dismiss to it is published as the three-way diff between file, base
    and ledger. That diff already derives the right events from what the file
    now SAYS (a repeater that reopened as TODO yields no dismissal). Every other
    file is appended to directly, so the caller must choose the events itself.
    """
    from org_space import ledger_space_for_file
    space = ledger_space_for_file(file_path)
    if space is None:
        return False
    from ledger_project_org import phase, ORG
    return phase(space) in (1, 2) and Path(file_path).resolve() == (space / ORG).resolve()


def _readonly_space(args):
    """The space whose read-only list `args.file` is (phase F), else None.

    In such a space the adapter never writes the list: it applies the change to
    a scratch copy of the ledger's own rendering, records the difference as
    events (`org_readonly.commit_text`) and regenerates the list.
    """
    if getattr(args, "_generated_scratch", False) or not getattr(args, "file", None):
        return None
    if not _generated_target(args.file):
        return None
    from org_space import ledger_space_for_file
    import org_readonly
    space = ledger_space_for_file(args.file)
    return space if space is not None and org_readonly.enabled(space) else None


def _via_ledger(command, args, space, observe=()):
    import copy
    import tempfile
    import org_readonly
    real = Path(args.file).resolve()
    with tempfile.TemporaryDirectory(prefix="org-readonly-") as d:
        scratch = Path(d) / space.name / "org" / real.name
        scratch.parent.mkdir(parents=True)
        base = org_readonly.ledger_text(space)  # the text this edit starts from (review B4)
        scratch.write_text(base, encoding="utf-8")
        scratch_args = copy.copy(args)
        scratch_args.file = str(scratch)
        scratch_args._generated_scratch = True
        out = command(scratch_args)
        if not isinstance(out, dict) or out.get("error"):
            return out
        creates = {}
        if out.get("_create_payload"):
            creates[out["id"]] = out.pop("_create_payload")
        ledger = org_readonly.commit_text(space, scratch.read_text(encoding="utf-8"), creates=creates, base=base)
    out.pop("observed", None)
    out["ledger"] = ledger
    out["file"] = str(real)
    if observe and out.get("id"):
        out["observed"] = _observed(real, out["id"], set(observe))
    return out


def _ledger_emit_close(file_path, node, reason):
    """Dismiss the ledger item iff the org task ACTUALLY closed.

    `ws.transition(node, "DONE")` on a task with a SCHEDULED repeater does not
    close it: org-workspace advances the date and reopens it as TODO. Deciding
    from the requested state instead of the resulting one dismissed live
    recurring tasks, and dismissal is terminal (DIP-0034). Returns the actor,
    or None when nothing was appended.
    """
    kind = _DISMISS_KIND.get(node.todo or "")
    if kind is None or not node.id() or _generated_target(file_path):
        return None
    return _ledger_emit(file_path, "item.dismiss",
                        {"id": node.id(), "kind": kind, "reason": reason})


def _actor_is_agent(requested_by=None):
    """True when this writer is an agent principal (principals.yaml kind: agent)
    filing for itself -- not when a person asked for the task (requested_by
    names a human principal: the owner's own request through an agent).

    Unknown or unreadable identity answers False: the stamp only ever ADDS a
    review, and a fresh install without a registry has no agents."""
    try:
        _sys.path.insert(0, str(Path(__file__).resolve().parent))
        import actor_identity
        from actor_identity import principal_of, resolve
        actor, _source = resolve()
        if not actor:
            return False
        # An explicit DATACORE_ROOT with no registry of its own yet (actor_identity
        # never borrows one for it since 2026-10-08) would make every agent look
        # unknown, and its :AI: tasks run unreviewed (MEM-57). For this read-only
        # check, and only then, the registry beside this code answers: the stamp
        # only ever ADDS a review.
        path = None
        if not Path(actor_identity.PRINCIPALS).exists():
            beside = Path(__file__).resolve().parents[1] / "registry" / "principals.yaml"
            path = beside if beside.exists() else None
        _name, entry = principal_of(actor, path)
        if (entry or {}).get("kind") != "agent":
            return False
        if requested_by:
            _who, requester = principal_of(str(requested_by), path)
            if (requester or {}).get("kind") == "human":
                return False
        return True
    except Exception:
        return False


def _ledger_emit(file_path, event_type, payload):
    from org_space import ledger_space_for_file
    space = ledger_space_for_file(file_path)
    if space is None:
        return None
    import taskledger
    if taskledger.switched(space):  # its list changes only through the task ledger (_via_ledger); inbox stays text
        return None
    from ledger_project_org import phase, ORG
    # Determine authority before the optional Phase-0 mirror error boundary.
    # An unreadable/invalid marker cannot downgrade a Phase-1 write to optional.
    authoritative = phase(space) == 1
    try:
        _sys.path.insert(0, str(Path(__file__).resolve().parent))
        from ledger.log import EventLog
        from actor_identity import this_actor
        # STRICT (owner follow-up Q2): an undeclared host raises UndeclaredActor
        # here, before any event is planned -- in Phase 1 that propagates (the
        # write is refused and the caller rolls Org back); in Phase 0 the
        # mirror stays optional, as for any other ledger failure.
        actor = this_actor(strict=True)
        if authoritative and Path(file_path).resolve() == (space / ORG).resolve() and event_type in ('item.update', 'item.dismiss'):
            from ledger.fold import fold
            from ledger.log import read_events
            from ledger.projection_state import sync_generated
            from ledger.hub import authoritative_state  # hub spaces: admission + policy (Codex re-audit, finding 2)
            sync_generated(space, authoritative_state(space), actor)
        else:
            EventLog(space, actor).append(event_type, payload)
        return actor
    except Exception:      # Phase 0 keeps authored Org as its durable source.
        if authoritative:
            raise  # Phase 1 must not acknowledge a failed authoritative write.
        return None

def _observed(file_path, task_id, keys):
    """Re-read the task FROM DISK and report what is actually there.

    RETURN EVIDENCE, NOT A CLAIM (datacore#173). `{"updated": true}` asserts a
    success the caller cannot check, and on 2026-09-08 sixteen writes each
    reported success while five had silently reverted by morning -- schedules
    back to their old dates, a WAITING task back at NEXT. The caller was told
    sixteen times that work was rescheduled and could not tell which four rows
    were real.

    Returned as `observed`, alongside the existing `changes`. `changes` is what
    was asked for; `observed` is what the file says afterwards. When they
    disagree, the write did not take.
    """
    try:
        ws = _load_ws(file_path)
        node = ws.find_by_id(task_id)
        if node is None:
            return {"_error": "task not found on re-read"}
        props = node.properties or {}
        out = {k: props.get(k) for k in keys if k not in ("STATE", "SCHEDULED", "DEADLINE")}
        if "STATE" in keys:
            out["STATE"] = node.todo
        for k in ("SCHEDULED", "DEADLINE"):
            if k in keys:
                out[k] = str(getattr(node, k.lower(), None) or props.get(k) or "")
        return out
    except Exception as exc:      # noqa: BLE001 — evidence is best-effort
        return {"_error": f"{type(exc).__name__}: {exc}"}


def cmd_add(args):
    """Add a new task to an org file."""
    space = _readonly_space(args)
    if space is not None:
        return _via_ledger(cmd_add, args, space)
    ws = _load_ws(args.file)
    file_path = Path(args.file).resolve()

    # HARD RULE: new tasks go to inbox.org (GTD single capture point).
    #
    # Enforced HERE because this is the one choke point every writer shares —
    # the MCP's add_task, the CLI, and anything shelling out to this adapter.
    # The MCP already targeted inbox.org by itself, but nothing stopped a
    # direct --file at next_actions.org, and I did exactly that tonight when
    # restoring three recovered tasks. A rule only the well-behaved callers
    # follow is a convention, not a rule.
    #
    # --parent-id / --parent are exempt: attaching a SUBTASK to an existing
    # task is not capture, and forcing it into inbox would orphan it from the
    # parent it exists to hang from.
    is_subtask = bool(getattr(args, "parent_id", None) or getattr(args, "parent", None))
    if not is_subtask and file_path.name != "inbox.org":
        if not getattr(args, "allow_any_file", False):
            return {"error": f"new tasks go to inbox.org, not {file_path.name} "
                             "(GTD single capture point). Pass --allow-any-file "
                             "only for a deliberate migration or repair, or for "
                             "a generator whose output is already a clarified "
                             "next action (ventures cadence_runner)."}

    # Auto-CREATED timestamp
    if args.created:
        created = args.created
    else:
        now = datetime.now()
        _days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        created = f"[{now.strftime('%Y-%m-%d')} {_days[now.weekday()]} {now.strftime('%H:%M')}]"

    # Parse tags. Sanitised before they reach the file: an org tag carrying a
    # hyphen voids the entire tag string on that heading, silently.
    tags = None
    if args.tags:
        raw = args.tags.strip(":")
        tags = sanitize_org_tags(raw.replace(",", ":").split(":")) or None

    # Priority belongs in the heading as [#A], not in PROPERTIES
    heading = f"[#{args.priority}] {args.heading}" if args.priority else args.heading

    # A Phase 1 space's next_actions.org is generated from the ledger. The node
    # is still built here -- the ledger payload is read from it -- but the file
    # that remains is the projection, never this adapter's layout (below).
    generated = _generated_target(file_path)
    generated_before = watch_file(file_path)["before"] if generated else None

    # Find parent node
    parent_node = None
    if getattr(args, 'parent_id', None):
        parent_node = ws.find_by_id(args.parent_id)
        if parent_node is None:
            return {"error": f"Parent ID not found: {args.parent_id}"}
    elif getattr(args, 'parent', None):
        search = args.parent.lower()
        for n in ws.all_nodes():
            if n.heading.lower() == search:
                parent_node = n
                break
        if parent_node is None:
            return {"error": f"Parent heading not found: {args.parent}"}
    elif not generated and not getattr(args, "_generated_scratch", False):
        # Default: first level-1 heading. Not in a generated file: it has no
        # sections, and its first heading is just some task.
        for n in ws.all_nodes():
            if n.level == 1:
                parent_node = n
                break

    # Build extra properties.  Values containing \n are separated into
    # multiline_props and routed through ws.set_property() after node creation
    # because create_node() writes kwargs directly as `:KEY: {v}` — bare
    # unindented continuation lines — while set_property() calls
    # set_multiline_property() which produces correct `|`-continuation format.
    extra_props = {}
    extra_props["CREATED"] = created
    multiline_props = {}
    if getattr(args, 'property', None):
        for prop in args.property:
            if "=" in prop:
                k, v = prop.split("=", 1)
                v = v.replace("\\n", "\n")  # handle \n escape sequences like --body does
                if "\n" in v:
                    multiline_props[k] = v
                else:
                    extra_props[k] = v

    # MEM-57: a task an AGENT files for the fleet is machine-made. The
    # nightshift gate keys on :ORIGIN: and reads an unmarked task as the
    # owner's own, so an :AI: task Miles filed here ran without Winston's
    # review. Stamped at this choke point, unless the caller said otherwise.
    if tags and any(t == "AI" or t.startswith("AI") for t in tags) \
            and "ORIGIN" not in extra_props and "ORIGIN" not in multiline_props \
            and _actor_is_agent(getattr(args, "requested_by", None)
                                or _os.environ.get("DATACORE_REQUESTED_BY")):
        extra_props["ORIGIN"] = "agent"

    # Body text
    body = getattr(args, 'body', None)

    node = ws.create_node(
        file_path,
        heading=heading,
        state=args.state or "TODO",
        tags=tags,
        parent=parent_node,
        body=body,
        **extra_props,
    )

    node_id = node.id()

    # Multi-line properties: written via set_property() which uses
    # set_multiline_property() and serialises | continuations correctly.
    for k, v in multiline_props.items():
        ws.set_property(node, k, v)

    # SCHEDULED must be a planning keyword BEFORE :PROPERTIES:, not inside it.
    if args.scheduled:
        try:
            sched_dt = datetime.strptime(args.scheduled, "%Y-%m-%d")
        except ValueError:
            return {"error": f"Invalid scheduled date format: '{args.scheduled}'. Use YYYY-MM-DD."}
        ws.set_scheduled(node, sched_dt.date())
        ws.save(file_path)
    elif multiline_props:
        # No scheduled block ran its save; flush the dirty multiline property
        # changes that set_property() left in memory.
        ws.save(file_path)

    from ledger.genesis import task_payload, valid_time
    created_date, rung = valid_time(node)
    _create_payload = task_payload(node, file_path.parent.parent.name, created_date, rung)
    _create_payload.update(
        requested_by=getattr(args, "requested_by", None) or _os.environ.get("DATACORE_REQUESTED_BY") or None,
        hops=int(_os.environ.get("DATACORE_HOPS") or 0),
    )
    # An explicit `:ASSIGNEE:` names the writer; role tags are the fallback.
    from ledger.genesis import assignee_of
    _assignee = (assignee_of(_create_payload["org"].get("properties"))
                 or _assignee_from_tags(file_path, sorted(tags) if tags else None))
    if _assignee:
        _create_payload["assignee"] = _assignee
    if generated:
        return _add_to_generated(file_path, generated_before, _create_payload, node_id, args.heading)
    if getattr(args, "_generated_scratch", False):
        # A read-only list (phase F): the caller records this payload.
        return {"added": True, "id": node_id, "heading": args.heading,
                "_create_payload": _create_payload}
    emitted = _ledger_emit(file_path, "item.create", _create_payload)
    return {"added": True, "id": node_id, "heading": args.heading,
            "ledger_actor": emitted}


def _add_to_generated(file_path, before, payload, node_id, heading):
    """Create the task in the ledger, then re-render the generated file from it.

    Writing the heading into the projection and appending `item.create` beside
    it left a file item the projection base had never seen. The first time the
    ledger's copy moved on (another host's edit) or rendered differently, the
    three-way merge met base-absent / file-present / ledger-different and
    refused the whole space -- the system space on the overnight host, 2026-09-23 to 09-27,
    which stopped every night's task admission. Rendered from the ledger, the
    file and its base agree with the record by construction.
    """
    from org_space import ledger_space_for_file
    from ledger_project_org import project_space
    # Undo this adapter's own layout before the ledger hears of the task.
    delete_file(file_path) if before is None else write_org_text(file_path, before)
    emitted = _ledger_emit(file_path, "item.create", payload)
    line = project_space(ledger_space_for_file(file_path))
    out = {"added": True, "id": node_id, "heading": heading, "ledger_actor": emitted}
    if line.startswith("REFUSED"):
        # The task IS recorded; the file already held changes the ledger has not
        # admitted, and the next ingest-then-project cycle renders it.
        out["projection"] = "deferred: " + line
    return out


# ---------------------------------------------------------------------------
# complete
# ---------------------------------------------------------------------------

def cmd_complete(args):
    """Mark a task DONE, matched by title substring or ID."""
    space = _readonly_space(args)
    if space is not None:
        return _via_ledger(cmd_complete, args, space, observe=("STATE",))
    ws = _load_ws(args.file)

    if not getattr(args, 'id', None) and not getattr(args, 'title', None):
        return {"error": "Must provide --title or --id"}

    node = None
    if args.id:
        node = ws.find_by_id(args.id)
    else:
        # Title substring match (case-insensitive)
        search = args.title.lower()
        best = None
        for n in ws.all_nodes():
            if n.todo and search in n.heading.lower():
                best = n
                break
        node = best

    if node is None:
        return {"error": f"No matching task found for '{args.title or args.id}'"}

    if ws.state_config.is_terminal(node.todo or ""):
        return {"error": f"Task already in terminal state: {node.todo}", "heading": node.heading}

    file_path = Path(args.file).resolve()
    warnings = [w for w in [_transition_warning(node, "DONE")] if w]
    ws.transition(node, "DONE")
    ws.save(file_path)
    # A repeater reopened as TODO with SCHEDULED advanced: that is a new cycle,
    # not a closure, so the ledger hears an update, never a dismissal.
    repeated = node.todo != "DONE"

    # THE LEDGER HEARS ABOUT COMPLETIONS TOO. `cmd_add` has emitted
    # `item.create` since DIP-0046 C4b; complete and update emitted nothing, so
    # every state change and every property edit an agent made lived only in the
    # org file. For a Phase 1 space that file is a PROJECTION regenerated hourly
    # from the ledger, so the edit survives until the next cycle and then
    # silently reverts. For inbox.org it survives, but the ledger -- the record
    # every other reader consults -- stays wrong until the nightly sweep.
    #
    # A heading without an :ID: has no ledger identity to address; appending
    # `{"id": null}` only filed an orphan event (ID-less habits, 0-personal).
    emitted = None
    if node.id() and _generated_target(file_path):
        emitted = _ledger_emit(file_path, "item.dismiss", {"id": node.id()})  # diff decides
    elif node.id() and not repeated:
        emitted = _ledger_emit_close(file_path, node, "completed via org_workspace_adapter")
    elif node.id():
        from ledger.genesis import task_payload, valid_time
        created_date, rung = valid_time(node)
        current = task_payload(node, file_path.parent.parent.name, created_date, rung)
        emitted = _ledger_emit(file_path, "item.update", {
            "id": node.id(), "state": current["state"], "scheduled": current["scheduled"],
            "org": {"properties": current["org"]["properties"]}})
    out = {"completed": True, "repeated": repeated, "heading": node.heading, "id": node.id(),
           "ledger_actor": emitted,
           "observed": _observed(file_path, node.id(), {"STATE"})}
    if warnings:
        out["warnings"] = warnings
    return out


# ---------------------------------------------------------------------------
# agenda
# ---------------------------------------------------------------------------

def cmd_agenda(args):
    """List open tasks SCHEDULED up to N days ahead, including missed dates.

    TSK-7: a task scheduled in the past and still open stays on the agenda
    flagged ``overdue`` instead of silently dropping out the day after its
    date (Query.agenda's window starts today). Finished tasks do not show.
    """
    from org_workspace.query import _to_date
    ws = _load_ws(args.file)
    today = date.today()
    end = today + timedelta(days=args.days)
    state_config = ws.state_config
    picked = []
    for n in ws.all_nodes():
        d = _to_date(n.scheduled) if n.scheduled is not None else None
        if d is None or d > end:
            continue
        if n.todo and state_config.is_terminal(n.todo):
            continue
        picked.append((d, n))
    picked.sort(key=lambda p: p[0])
    tasks = []
    for d, n in picked:
        task = _node_to_dict(n)
        task["days_until"] = (d - today).days
        task["overdue"] = d < today
        tasks.append(task)
    return {"days": args.days, "count": len(tasks),
            "overdue": sum(1 for t in tasks if t["overdue"]), "tasks": tasks}


# ---------------------------------------------------------------------------
# deadlines
# ---------------------------------------------------------------------------

def cmd_deadlines(args):
    """List tasks with DEADLINE within the next N days."""
    from org_workspace import Query
    from org_workspace.query import _to_date
    ws = _load_ws(args.file)
    q = Query(ws)
    nodes = q.deadlines(days=args.days)
    today = date.today()

    results = []
    for n in nodes:
        d = _to_date(n.deadline)
        days_remaining = (d - today).days if d else None
        task = _node_to_dict(n)
        task["days_remaining"] = days_remaining
        task["overdue"] = (days_remaining is not None and days_remaining < 0)
        task["urgency"] = (
            "overdue" if days_remaining is not None and days_remaining < 0
            else "critical" if days_remaining is not None and days_remaining <= 3
            else "soon" if days_remaining is not None and days_remaining <= 7
            else "upcoming"
        )
        results.append(task)

    return {
        "days_window": args.days,
        "total": len(results),
        "overdue": sum(1 for r in results if r["overdue"]),
        "tasks": results,
    }


# ---------------------------------------------------------------------------
# archive-done
# ---------------------------------------------------------------------------

def cmd_archive_done(args):
    """Archive terminal-state tasks older than N days."""
    from org_workspace import archive_done, default_archive_path
    ws = _load_ws(args.file)
    file_path = Path(args.file).resolve()

    if args.dry_run:
        # Preview: find candidates without archiving
        from org_workspace.query import _to_date
        cutoff = date.today() - timedelta(days=args.min_age)
        candidates = []
        for node in ws.all_nodes():
            if not node.todo or not ws.state_config.is_terminal(node.todo):
                continue
            if node.level < 3:
                continue
            closed = _to_date(node.closed)
            if closed and closed < cutoff:
                age = (date.today() - closed).days
                candidates.append({
                    "heading": node.heading,
                    "id": node.id(),
                    "closed_date": closed.isoformat(),
                    "age_days": age,
                })
        return {"dry_run": True, "total_candidates": len(candidates), "candidates": candidates}

    # Ensure archive file loaded if it exists
    archive_path = default_archive_path(file_path)
    archive_created = not archive_path.exists()
    if archive_created:
        ws._safe_write(archive_path, "#+TITLE: Archive\n")
    ws.load(archive_path)

    archived = archive_done(ws, older_than_days=args.min_age)
    ws.save_all()

    written = ([str(file_path), str(archive_path)] if archived
               else [str(archive_path)] if archive_created else [])
    return {"dry_run": False, "archived_count": len(archived), "archived": archived,
            "written_files": written}


# ---------------------------------------------------------------------------
# project-health
# ---------------------------------------------------------------------------

def cmd_project_health(args):
    """Analyze project health: stuck, empty, no next actions."""
    ws = _load_ws(args.file)
    terminal = ws.state_config.terminal_states
    stale_days = getattr(args, 'stale_days', None)

    # Pre-build children index: project_node_id -> child state counts.
    # Single O(N) pass instead of O(N*M) nested iteration.
    all_nodes = list(ws.all_nodes())
    project_children: dict[str, dict] = {}  # heading -> counts

    for node in all_nodes:
        if node.level <= 2 or not node.todo:
            continue
        # Walk up to find the level-2 ancestor (project node)
        parent = node.parent
        while parent and parent.level > 2:
            parent = parent.parent
        if parent and parent.level == 2 and parent.heading not in (None, ""):
            key = parent.heading
            if key not in project_children:
                project_children[key] = {"total": 0, "todo": 0, "next": 0, "waiting": 0, "done": 0}
            cs = node.todo.lower()
            project_children[key]["total"] += 1
            if cs in project_children[key]:
                project_children[key][cs] += 1

    # Build stale threshold if requested
    stale_cutoff = None
    if stale_days is not None:
        from datetime import timedelta
        stale_cutoff = date.today() - timedelta(days=stale_days)

    projects = []
    for node in all_nodes:
        if node.level != 2:
            continue
        state = node.todo or ""
        if state in terminal:
            continue

        children = project_children.get(node.heading, {"total": 0, "todo": 0, "next": 0, "waiting": 0, "done": 0})

        issues = []
        if children["total"] > 0 and children["next"] == 0 and children["todo"] == 0:
            issues.append("no_active_tasks")
        if children["total"] == 0:
            issues.append("empty_project")
        if children["waiting"] > 0 and children["next"] == 0 and children["todo"] == 0:
            issues.append("all_waiting")
        if stale_cutoff and node.scheduled:
            from org_workspace.query import _to_date
            sched = _to_date(node.scheduled)
            if sched and sched < stale_cutoff:
                issues.append("stale")

        # Get parent (focus area) heading
        focus_area = node.parent.heading if node.parent else None

        projects.append({
            "name": node.heading,
            "id": node.id(),
            "state": state or None,
            "focus_area": focus_area,
            "tasks": children,
            "issues": issues,
            "healthy": len(issues) == 0,
        })

    healthy = [p for p in projects if p["healthy"]]
    stuck = [p for p in projects if not p["healthy"]]

    return {
        "total_projects": len(projects),
        "healthy": len(healthy),
        "stuck": len(stuck),
        "stuck_projects": stuck,
    }


# ---------------------------------------------------------------------------
# effort-summary
# ---------------------------------------------------------------------------

def cmd_effort_summary(args):
    """Aggregate effort estimates by focus area."""
    ws = _load_ws(args.file)
    states = [s.strip() for s in args.states.split(",")] if args.states else ["TODO", "NEXT"]

    by_area: dict[str, dict] = {}
    total_minutes = 0
    task_count = 0

    for node in ws.all_nodes():
        if node.todo not in states:
            continue

        effort_str = node.properties.get("EFFORT")
        if not effort_str:
            continue

        minutes = _parse_effort(effort_str)
        if minutes is None:
            continue

        # Walk up to level-1 heading for focus area
        focus_area = "Uncategorized"
        parent = node.parent
        while parent:
            if parent.level == 1:
                focus_area = parent.heading
                break
            parent = parent.parent

        if focus_area not in by_area:
            by_area[focus_area] = {"minutes": 0, "tasks": 0}
        by_area[focus_area]["minutes"] += minutes
        by_area[focus_area]["tasks"] += 1
        total_minutes += minutes
        task_count += 1

    areas = [
        {
            "focus_area": name,
            "hours": round(data["minutes"] / 60, 1),
            "tasks": data["tasks"],
        }
        for name, data in sorted(by_area.items(), key=lambda x: -x[1]["minutes"])
    ]

    return {
        "total_hours": round(total_minutes / 60, 1),
        "total_tasks_with_effort": task_count,
        "by_focus_area": areas,
    }


def _parse_effort(s: str) -> int | None:
    """Parse effort string to minutes. Handles H:MM and plain N formats."""
    import re
    s = s.strip()
    m = re.match(r"^(\d+):(\d{2})$", s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.match(r"^(\d+)$", s)
    if m:
        return int(m.group(1))
    return None


# ---------------------------------------------------------------------------
# duplicates
# ---------------------------------------------------------------------------

def cmd_duplicates(args):
    """Find near-duplicate task titles using SequenceMatcher."""
    from difflib import SequenceMatcher
    ws = _load_ws(args.file)
    terminal = ws.state_config.terminal_states
    threshold = args.threshold

    query_lower = args.title.lower()
    duplicates = []

    for node in ws.all_nodes():
        if not node.todo or node.todo in terminal:
            continue
        existing_lower = node.heading.lower()
        ratio = SequenceMatcher(None, query_lower, existing_lower).ratio()
        if ratio >= threshold:
            d = _node_to_dict(node)
            d["similarity"] = round(ratio, 2)
            duplicates.append(d)

    duplicates.sort(key=lambda x: -x["similarity"])
    return {
        "query": args.title,
        "threshold": threshold,
        "has_duplicates": len(duplicates) > 0,
        "duplicates": duplicates[:10],
    }


# ---------------------------------------------------------------------------
# ensure-ids
# ---------------------------------------------------------------------------

class _CommitAnchor:
    """The identity of a heading that ARRIVED without one, the same on every host.

    Fleet week simulation, finding 8 (2026-09-30): a heading committed without
    an :ID: reached two hosts, each host's ingest minted its own random UUID,
    and their next converge conflicted on the :ID: line ("human needed").

    Identity is still never inferred from a title (org_transaction.new_org_id):
    two captures with the same words are two tasks. What makes two hosts'
    copies the SAME heading is the commit that brought it, so a heading that is
    already committed gets uuid5(the oldest commit that added its text to this
    file, the file's repository path, the text, its position among identical
    un-identified headings in the file). A heading not committed yet -- a fresh
    local capture -- and any file outside git get a random identity, as before.
    Any git failure falls back to random: never worse than before.
    """
    NS = uuid.UUID("5b0e7c52-8f1e-4c1a-9d57-3f2d6c0a9e11")

    def __init__(self, path: Path):
        self.dir, self.name, self.rel = path.parent, path.name, None
        r = self._git("ls-files", "--full-name", "--error-unmatch", "--", self.name)
        if r:
            self.rel = r.splitlines()[0].strip()

    def _git(self, *args: str) -> str | None:
        try:
            r = subprocess.run(["git", "-C", str(self.dir), *args], capture_output=True, text=True,
                               timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    def id_for(self, heading: str, k: int) -> str | None:
        if not self.rel or not heading.strip():
            return None
        out = self._git("log", "--reverse", "--format=%H", "-S", heading, "--", self.name)
        commit = (out or "").split("\n", 1)[0].strip()
        if not commit:
            return None
        return str(uuid.uuid5(self.NS, "\0".join((commit, self.rel, heading, str(k)))))


def cmd_ensure_ids(args):
    """Add :ID: properties to EVERY heading that lacks one, task or not.

    Uses workspace.set_property() so mutations go through the official API
    (read-copy-merge-assign protocol, dirty tracking). After saving, reloads
    so the ID index is updated for any subsequent in-process lookups.

    New captures use independent UUIDs, including identical headings created
    in separate files or on separate hosts. Existing identities never change.
    A heading that is already COMMITTED without an ID gets the same identity on
    every host that pulled it (see _CommitAnchor).

    PLAIN HEADINGS COUNT. This skipped anything without a todo state, while
    `genesis._section_payload` documents the opposite as its premise --
    "`ensure-ids` gives EVERY heading an id, including plain section headings
    like `* Operations`" -- and the ledger projection requires it: `snapshot()`
    refuses a file with any heading that has no ID, with the message "ingest
    before projecting". Ingest could never clear it, because ingest is what
    skipped the heading. So one `* Someday` typed into a Phase-1 inbox.org
    stopped that space's hourly cycle permanently, and the error named the
    remedy that could not work. Every heading gets an identity; the import
    admits state-less ones as sections, which is what the projector already
    renders them back as.
    """
    ws = _load_ws(args.file)
    file_path = Path(args.file).resolve()

    # Seed seen_ids with existing IDs so we never collide with them.
    seen_ids: set[str] = set()
    for node in ws.all_nodes():
        if node.id():
            seen_ids.add(node.id())

    pending = []
    anchor = _CommitAnchor(file_path)
    ordinal: dict[str, int] = {}
    for node in ws.all_nodes():
        if node.id():
            continue
        k = ordinal[node.heading] = ordinal.get(node.heading, -1) + 1
        new_id = anchor.id_for(node.heading, k) or new_org_id()
        while new_id in seen_ids:
            new_id = new_org_id()
        seen_ids.add(new_id)
        pending.append((node, new_id))

    added = []
    for node, new_id in pending:
        ws.set_property(node, "ID", new_id)   # official mutation: marks dirty
        added.append({"heading": node.heading, "id": new_id})

    if added:
        ws.save(file_path)
        ws.reload(file_path)  # updates ID index so find_by_id() works immediately

    return {"added_count": len(added), "nodes": added,
            "written_files": [str(file_path)] if added else []}


# ---------------------------------------------------------------------------
# write-clock
# ---------------------------------------------------------------------------

def cmd_write_clock(args):
    """Write a CLOCK entry to a task's LOGBOOK, matched by title or ID."""
    from org_workspace.log import add_clock_entry
    space = _readonly_space(args)
    if space is not None:
        return _via_ledger(cmd_write_clock, args, space)
    ws = _load_ws(args.file)
    file_path = Path(args.file).resolve()

    if not getattr(args, 'id', None) and not getattr(args, 'title', None):
        return {"error": "Must provide --title or --id"}

    # Find node
    node_view = None
    if getattr(args, 'id', None):
        node_view = ws.find_by_id(args.id)
    elif getattr(args, 'title', None):
        search = args.title.lower()
        for n in ws.all_nodes():
            if n.todo and search in n.heading.lower():
                node_view = n
                break

    if node_view is None:
        return {"error": f"No matching task found for '{getattr(args, 'title', None) or getattr(args, 'id', None)}'"}

    # Parse times
    try:
        start_dt = datetime.fromisoformat(args.start)
        end_dt = datetime.fromisoformat(args.end)
    except ValueError as e:
        return {"error": f"Invalid time format: {e}"}

    add_clock_entry(node_view._node, start_dt, end_dt)
    # No public write_clock API; mark dirty then save.
    # If _mark_dirty is removed in a future library version, reload+save still works.
    try:
        ws._mark_dirty(file_path)
    except AttributeError:
        ws.reload(file_path)  # fallback: force re-parse so save() sees changes
    ws.save(file_path)

    duration = end_dt - start_dt
    hours, remainder = divmod(int(duration.total_seconds()), 3600)
    minutes = remainder // 60

    return {
        "logged": True,
        "heading": node_view.heading,
        "start": args.start,
        "end": args.end,
        "duration": f"{hours}:{minutes:02d}",
    }


# ---------------------------------------------------------------------------
# move
# ---------------------------------------------------------------------------

def cmd_move(args):
    """Move a task from one file to another, preserving all properties and body."""
    from_path = Path(args.source).resolve()
    to_path = Path(args.target).resolve()

    # Out of a Phase 1 space's generated file a move is a removal the projection
    # puts back (a duplicate), so it stays refused. INTO one it is admission:
    # the task is created in the ledger and the file re-rendered from it (owner,
    # fleet console 2026-10-30) -- refused, the nightly inbox run could never
    # file a single next action and left it in the inbox every night.
    if _generated_target(to_path) and not _generated_target(from_path):
        return _admit_to_generated(args, from_path, to_path)
    for end in (from_path, to_path):
        if _generated_target(end):
            return {"error": f"{end} is generated from the ledger (Phase 1, DIP-0046); a move "
                             "cannot reach the ledger. Capture into inbox.org, or change the "
                             "task's state with update (DEFERRED for someday)."}

    ws = _load_ws(args.source, args.target)

    # Find node in source
    node = None
    if getattr(args, 'id', None):
        node = ws.find_by_id(args.id)
    elif getattr(args, 'title', None):
        search = args.title.lower()
        for n in ws.all_nodes():
            if n.path == from_path and n.todo and search in n.heading.lower():
                node = n
                break

    if node is None:
        return {"error": f"Task not found in {args.source}: '{args.id or args.title}'"}

    if node.path != from_path:
        return {"error": f"Task found but not in source file {args.source}"}

    # Find target parent
    target_parent = None
    if getattr(args, 'parent_id', None):
        target_parent = ws.find_by_id(args.parent_id)
        if target_parent is None:
            return {"error": f"Target parent ID not found: {args.parent_id}"}
    elif getattr(args, 'parent', None):
        search = args.parent.lower()
        for n in ws.all_nodes():
            if n.path == to_path and n.heading.lower() == search:
                target_parent = n
                break
        if target_parent is None:
            return {"error": f"Target parent not found in {args.target}: '{args.parent}'"}

    # Capture parent heading before refile (refile reloads, making NodeViews stale)
    if target_parent is not None:
        if target_parent.path != to_path:
            return {"error": "Target parent must be in the target file"}
        ancestor = target_parent.node
        while ancestor is not None:
            if ancestor is node.node:
                return {"error": "Cannot move a task into itself or its descendant"}
            ancestor = ancestor.parent
    parent_heading = target_parent.heading if target_parent else None

    # Refile
    refiled = ws.refile(node, to_path, target_parent)
    ws.save_all()

    return {
        "moved": True,
        "id": refiled.id(),
        "heading": refiled.heading,
        "from": str(from_path),
        "to": str(to_path),
        "parent": parent_heading,
    }


def _admit_to_generated(args, from_path, to_path):
    """Move a capture into a generated next_actions.org through the ledger.

    Created in the ledger when it is not there yet (a hand- or mail-written
    capture), kept as it is when it is live (captured through `add`), refused
    when the ledger already closed it. Only after the ledger holds it live does
    it leave the source file, and the projection is re-rendered from the ledger,
    as `_add_to_generated` does for a new task.
    """
    from org_space import ledger_space_for_file
    from ledger_project_org import project_space
    from ledger.hub import authoritative_state
    ws = _load_ws(args.source)
    node = ws.find_by_id(args.id) if getattr(args, "id", None) else None
    if node is None and getattr(args, "title", None):
        search = args.title.lower()
        node = next((n for n in ws.all_nodes()
                     if n.path == from_path and n.todo and search in n.heading.lower()), None)
    if node is None or node.path != from_path:
        return {"error": f"Task not found in {args.source}: '{args.id or args.title}'"}
    tid = node.id()
    if not tid:
        return {"error": "the task has no :ID:; run ensure-ids on the source first"}
    space = ledger_space_for_file(to_path)
    import taskledger
    if taskledger.switched(space):  # phase E (review S1): the capture becomes a create in the task ledger
        known = taskledger.state_of(space)[0].get(tid)
        if known is not None and known["state"] in taskledger.FINAL:
            return {"error": f"{tid} is already closed in the ledger ({known['state']}); left in {from_path.name}"}
        parent = getattr(args, "parent_id", None)
        if parent and parent not in taskledger.state_of(space)[0]:
            return {"error": f"Parent ID not found: {parent}"}
        if known is None:
            import org_readonly
            import uuid
            subtree, todo = [], [node]  # the capture and every subtask under it (verification of S1)
            while todo:
                n = todo.pop(0)
                if not n.id():
                    ws.set_property(n, "ID", uuid.uuid4().hex)  # the ledger keys every task by its id
                subtree.append(n)
                todo = list(n.children) + todo
            text = "\n".join(str(n._node) for n in subtree)
            org_readonly._commit_taskledger(space, text if text.startswith("*") else "* " + text,
                                            org_readonly.writer_here(), False, base="")
            if tid not in taskledger.state_of(space)[0]:
                return {"error": f"the ledger did not admit {tid}; left in {from_path.name}"}
        if parent and taskledger.state_of(space)[0][tid].get("parent") != parent:
            import org_readonly
            taskledger.Ledger(space, org_readonly.writer_here()).set(tid, parent=parent)
        ws.remove_node(node)
        ws.save(from_path)
        project_space(space)
        return {"moved": True, "admitted": True, "id": tid, "heading": node.heading,
                "from": str(from_path), "to": str(to_path)}
    item = authoritative_state(space).items.get(tid)
    if item is not None and item.status in ("dismissed", "archived", "verified"):
        return {"error": f"{tid} is already closed in the ledger ({item.status}); left in {from_path.name}"}
    if item is None:
        from ledger.genesis import task_payload, valid_time
        created_date, rung = valid_time(node)
        payload = task_payload(node, from_path.parent.parent.name, created_date, rung)
        # Its place in the inbox is not its place in the projection: a generated
        # file has no sections, so the task is top level unless a parent is named.
        payload.update(parent=getattr(args, "parent_id", None), level=None, outline=[])
        _ledger_emit(to_path, "item.create", payload)
        item = authoritative_state(space).items.get(tid)
        if item is None:
            return {"error": f"the ledger did not admit {tid}; left in {from_path.name}"}
    ws.remove_node(node)
    ws.save(from_path)
    line = project_space(space)
    out = {"moved": True, "admitted": True, "id": tid, "heading": node.heading,
           "from": str(from_path), "to": str(to_path)}
    if line.startswith("REFUSED"):
        out["projection"] = "deferred: " + line
    return out


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------

def cmd_show(args):
    """Show full details of a task including body and all properties."""
    ws = _load_ws(args.file)

    node = None
    if getattr(args, 'id', None):
        node = ws.find_by_id(args.id)
    elif getattr(args, 'title', None):
        search = args.title.lower()
        for n in ws.all_nodes():
            if n.todo and search in n.heading.lower():
                node = n
                break

    if node is None:
        return {"error": f"Task not found: '{args.id or args.title}'"}

    result = _node_to_dict(node)
    result["body"] = node.body.strip() if node.body else ""
    result["children"] = [
        {"heading": c.heading, "state": c.todo, "id": c.id()}
        for c in node.children
    ]
    return result


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------

def cmd_update(args):
    """Update fields on an existing task."""
    space = _readonly_space(args)
    if space is not None:
        keys = {"STATE", "SCHEDULED", "DEADLINE"} | {p.split("=", 1)[0] for p in (getattr(args, "property", None) or []) if "=" in p}
        return _via_ledger(cmd_update, args, space, observe=tuple(keys))
    ws = _load_ws(args.file)
    file_path = Path(args.file).resolve()

    # Find node
    node = None
    if getattr(args, 'id', None):
        node = ws.find_by_id(args.id)
    elif getattr(args, 'title', None):
        search = args.title.lower()
        for n in ws.all_nodes():
            if n.todo and search in n.heading.lower():
                node = n
                break

    if node is None:
        return {"error": f"Task not found: '{args.id or args.title}'"}

    changes = []
    warnings = []

    # State transition (G1: a move outside DIP-0009 v2.0 warns, then proceeds)
    if args.state:
        warning = _transition_warning(node, args.state)
        if warning:
            warnings.append(warning)
        ws.transition(node, args.state)
        changes.append(f"state→{args.state}")

    # Tags
    if args.tags:
        raw = args.tags.strip(":")
        tag_list = [t for t in raw.replace(",", ":").split(":") if t]
        ws.set_tags(node, tag_list)
        changes.append(f"tags→{tag_list}")

    # Properties
    if getattr(args, 'property', None):
        for prop in args.property:
            if "=" in prop:
                k, v = prop.split("=", 1)
                v = v.replace("\\n", "\n")  # handle \n escape sequences like --body does
                ws.set_property(node, k, v)  # routes \n values through set_multiline_property
                changes.append(f"{k}={v!r}")

    # Scheduled. "none" clears it: a task moved to NEXT or someday should not
    # keep a stale date that keeps it looking overdue.
    if args.scheduled:
        if args.scheduled.strip().lower() == "none":
            ws.set_scheduled(node, None)
            changes.append("scheduled→(cleared)")
        else:
            try:
                sched_dt = datetime.strptime(args.scheduled, "%Y-%m-%d").date()
            except ValueError:
                return {"error": f"Invalid date: '{args.scheduled}'. Use YYYY-MM-DD or 'none'."}
            ws.set_scheduled(node, sched_dt)
            changes.append(f"scheduled→{args.scheduled}")

    # Deadline, same rules as scheduled ("none" clears it).
    if getattr(args, 'deadline', None):
        if args.deadline.strip().lower() == "none":
            ws.set_deadline(node, None)
            changes.append("deadline→(cleared)")
        else:
            try:
                deadline_dt = datetime.strptime(args.deadline, "%Y-%m-%d").date()
            except ValueError:
                return {"error": f"Invalid date: '{args.deadline}'. Use YYYY-MM-DD or 'none'."}
            ws.set_deadline(node, deadline_dt)
            changes.append(f"deadline→{args.deadline}")

    # Heading
    if getattr(args, 'new_heading', None):
        ws.set_heading(node, args.new_heading)
        changes.append(f"heading→{args.new_heading}")

    ws.save(file_path)

    from ledger.genesis import task_payload, valid_time
    created_date, rung = valid_time(node)
    current = task_payload(node, file_path.parent.parent.name, created_date, rung)
    _props = current['org']['properties']
    _payload = {'id': node.id()}
    if getattr(args, 'new_heading', None):
        _payload['title'] = current['title']
    if args.state:
        _payload['state'] = current['state']
        if node.todo != args.state:
            # A repeater reopened instead of closing: the date and LAST_REPEAT
            # moved, and the ledger must hear that too.
            _payload['scheduled'] = current['scheduled']
            _payload['org'] = {'properties': _props}
    if args.tags:
        _payload['tags'] = current['tags']
        _payload['effective_tags'] = current['effective_tags']
    if args.scheduled:
        _payload['scheduled'] = current['scheduled']
    if getattr(args, 'deadline', None):
        _payload['deadline'] = current['deadline']
    if getattr(args, 'property', None):
        _payload['org'] = {'properties': _props}
        # Assigning later is how a backlog task becomes a delegation (owner,
        # 2026-11-15). `ASSIGNEE=` (empty) un-assigns. The ledger decides who
        # may change an assignee (hub_policy: approver, creator, owner, assignee).
        if any(str(kv).split('=', 1)[0].strip() == 'ASSIGNEE' for kv in args.property):
            from ledger.genesis import assignee_of
            _payload['assignee'] = assignee_of(_props)
    emitted = _ledger_emit(file_path, "item.update", _payload)
    if args.state:
        # DIP-0009 v2.0 ruling 5. An `item.update` carrying state DONE left the
        # ledger item live forever (the drift the ruling was made to end).
        emitted = _ledger_emit_close(file_path, node, f"closed as {node.todo} via org_workspace_adapter") or emitted

    _keys = set(_props) | {"STATE", "SCHEDULED", "DEADLINE"}
    out = {
        "updated": True,
        "id": node.id(),
        "heading": node.heading,
        "changes": changes,
        "ledger_actor": emitted,
        "observed": _observed(file_path, node.id(), _keys),
    }
    if warnings:
        out["warnings"] = warnings
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="org_workspace_adapter — CLI wrapper for GTD MCP tools"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # count
    p = sub.add_parser("count", help="Count active tasks")
    p.add_argument("--files", nargs="+", required=True, metavar="FILE")
    p.add_argument("--top-level", action="store_true",
                   help="count top-level CAPTURES, not every heading — the "
                        "meaningful unit for an inbox (see cmd_count)")

    # list
    p = sub.add_parser("list", help="List tasks")
    p.add_argument("--file", required=True)
    p.add_argument("--states", help="Comma-separated states (e.g. TODO,NEXT)")
    p.add_argument("--tags", help="Comma-separated tags to filter")
    p.add_argument("--limit", type=int)

    # add
    p = sub.add_parser("add", help="Add a new task (inbox.org only)")
    p.add_argument("--allow-any-file", action="store_true",
                   help="bypass the inbox-only rule: migrations and repairs only")
    p.add_argument("--file", required=True)
    p.add_argument("--heading", required=True)
    p.add_argument("--state", default="TODO")
    p.add_argument("--tags", help="Tags in :tag1:tag2: or tag1,tag2 format")
    p.add_argument("--scheduled", help="YYYY-MM-DD")
    p.add_argument("--priority", choices=["A", "B", "C"])
    p.add_argument("--created", help="Override CREATED timestamp")
    p.add_argument("--body", help="Task body text (use \\n for newlines)")
    p.add_argument("--requested-by", dest="requested_by", help="Principal on whose behalf this item is created")
    p.add_argument("--property", action="append", metavar="KEY=VALUE",
                   help="Extra property (repeatable)")
    p.add_argument("--parent", help="Parent heading to nest under")
    p.add_argument("--parent-id", dest="parent_id", help="Parent node ID to nest under")

    # complete
    p = sub.add_parser("complete", help="Mark task DONE")
    p.add_argument("--file", required=True)
    p.add_argument("--title", help="Title substring to match")
    p.add_argument("--id", help="Task :ID: to match")

    # agenda
    p = sub.add_parser("agenda", help="Scheduled tasks within N days")
    p.add_argument("--file", required=True)
    p.add_argument("--days", type=int, default=7)

    # deadlines
    p = sub.add_parser("deadlines", help="Deadline tasks within N days")
    p.add_argument("--file", required=True)
    p.add_argument("--days", type=int, default=14)

    # archive-done
    p = sub.add_parser("archive-done", help="Archive old DONE tasks")
    p.add_argument("--file", required=True)
    p.add_argument("--min-age", type=int, default=30, dest="min_age")
    p.add_argument("--dry-run", action="store_true", dest="dry_run")

    # project-health
    p = sub.add_parser("project-health", help="Analyze project health")
    p.add_argument("--file", required=True)
    p.add_argument("--stale-days", type=int, default=None, dest="stale_days",
                   help="Flag projects with no activity in N days as stale")

    # effort-summary
    p = sub.add_parser("effort-summary", help="Aggregate effort estimates")
    p.add_argument("--file", required=True)
    p.add_argument("--states", help="Comma-separated states (default: TODO,NEXT)")

    # duplicates
    p = sub.add_parser("duplicates", help="Find near-duplicate tasks")
    p.add_argument("--file", required=True)
    p.add_argument("--title", required=True)
    p.add_argument("--threshold", type=float, default=0.7)

    # ensure-ids
    p = sub.add_parser("ensure-ids", help="Add IDs to tasks missing them")
    p.add_argument("--file", required=True)

    # write-clock
    p = sub.add_parser("write-clock", help="Write CLOCK entry to LOGBOOK")
    p.add_argument("--file", required=True)
    p.add_argument("--title", help="Title substring to match")
    p.add_argument("--id", help="Task :ID: to match")
    p.add_argument("--start", required=True, help="ISO datetime: YYYY-MM-DDTHH:MM")
    p.add_argument("--end", required=True, help="ISO datetime: YYYY-MM-DDTHH:MM")

    # move
    p = sub.add_parser("move", help="Move task between files")
    p.add_argument("--from", required=True, dest="source", help="Source org file")
    p.add_argument("--to", required=True, dest="target", help="Target org file")
    p.add_argument("--title", help="Title substring to match in source")
    p.add_argument("--id", help="Task :ID: to match in source")
    p.add_argument("--parent", help="Target parent heading")
    p.add_argument("--parent-id", dest="parent_id", help="Target parent node ID")

    # show
    p = sub.add_parser("show", help="Show full task details")
    p.add_argument("--file", required=True)
    p.add_argument("--title", help="Title substring to match")
    p.add_argument("--id", help="Task :ID: to match")

    # update
    p = sub.add_parser("update", help="Update fields on existing task")
    p.add_argument("--file", required=True)
    p.add_argument("--title", help="Title substring to match")
    p.add_argument("--id", help="Task :ID: to match")
    p.add_argument("--state", help="New state (canon: TODO, NEXT, WAITING, "
                                   "REVIEW | DONE, DEFERRED, CANCELLED)")
    p.add_argument("--tags", help="Replace tags (:tag1:tag2: format)")
    p.add_argument("--scheduled", help="YYYY-MM-DD")
    p.add_argument("--deadline", help="YYYY-MM-DD, or 'none' to clear it")
    p.add_argument("--heading", dest="new_heading", help="New heading text")
    p.add_argument("--property", action="append", metavar="KEY=VALUE",
                   help="Set property (repeatable)")

    return parser


# Direct Python callers and CLI dispatch share the same lock/recovery boundary.
for _name, _function in list(globals().items()):
    if _name.startswith("cmd_") and callable(_function):
        globals()[_name] = serialized(_function)

COMMAND_MAP = {
    "count": cmd_count,
    "list": cmd_list,
    "add": cmd_add,
    "complete": cmd_complete,
    "agenda": cmd_agenda,
    "deadlines": cmd_deadlines,
    "archive-done": cmd_archive_done,
    "project-health": cmd_project_health,
    "effort-summary": cmd_effort_summary,
    "duplicates": cmd_duplicates,
    "ensure-ids": cmd_ensure_ids,
    "write-clock": cmd_write_clock,
    "move": cmd_move,
    "show": cmd_show,
    "update": cmd_update,
}


def main():
    parser = build_parser()
    args = parser.parse_args()

    cmd_fn = COMMAND_MAP.get(args.command)
    if cmd_fn is None:
        print(json.dumps({"error": f"Unknown command: {args.command}"}))
        sys.exit(1)

    try:
        result = cmd_fn(args)
    except Exception as e:
        import traceback
        result = {
            "error": str(e),
            "detail": traceback.format_exc()[-500:],
        }

    print(json.dumps(result))
    # A refusal that exits 0 is a failure that does not fail. The ventures
    # cadence runner checked only the exit code and believed every refused
    # write had succeeded -- 59 cadence runs, 0 tasks written, with the
    # cadence log advancing each time. The JSON is for the reader; the exit
    # code is for the caller, and both must say the same thing.
    if isinstance(result, dict) and result.get("error"):
        sys.exit(1)


if __name__ == "__main__":
    main()
