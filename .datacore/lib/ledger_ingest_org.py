#!/usr/bin/env python3
"""Bring org-created tasks into the ledger. The other half of the migration.

`genesis.import_space()` was written as a one-shot migration and run once, so
the ledger holds a snapshot of the org files as they were on 2026-08-10. Every
task captured since -- by `/process-inbox`, by the GTD MCP tools, by hand --
exists only in org. The ledger drifts a little further from reality each day
and nothing reports it.

The importer is already idempotent: `scan()` folds the ledger first and only
returns items it has never seen, keyed on the org `:ID:`. So the fix is not new
import logic, it is RUNNING the existing logic on a schedule.

Two things this does that a bare import_space() loop would not:

  IDS FIRST. A heading with no `:ID:` is invisible to the ledger -- there is
  nothing stable to key on, so it can neither be imported nor deduped. Capture
  does not always assign one, so ensure-ids runs before every scan. Without
  this the sweep silently ignores exactly the newest tasks.

  DRIFT IS REPORTED, NOT JUST FIXED. The count of items that had gone missing
  is the interesting number: a sweep that quietly imports 40 tasks looks
  identical to one that imports 0, and the difference is whether capture is
  reaching the ledger at all.

Usage:
    ledger_ingest_org.py [--root DIR] [--dry-run]
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import os
import time
from pathlib import Path

LIB = Path(__file__).resolve().parent

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ledger.fold import fold  # noqa: E402
from ledger.genesis import assignee_of, import_space, scan  # noqa: E402
from ledger.log import EventLog, read_events  # noqa: E402
from ledger_dismiss_orphans import confirm_and_dismiss  # noqa: E402
from file_utils import file_lock  # noqa: E402
from org_transaction import SafeOrgWorkspace, serialized  # noqa: E402

ACTIVE = ("TODO", "NEXT", "WAITING", "DEFERRED", "QUEUED", "WORKING", "REVIEW", "FAILED")
LIVE = ("created", "claimed", "granted")

#: Org states that close an item IN THE LEDGER, and the dismiss `kind` each
#: one means. DIP-0009 v2.0's transition table rules `DONE, CANCELLED ->
#: terminal`, so both must dismiss; leaving CANCELLED out is what made 33
#: cancelled tasks sit in the projection as permanent drift across four
#: spaces, holding `all_clean` false forever and turning box-projection-drift
#: into an alert that could never go green.
#:
#: DEFERRED IS DELIBERATELY ABSENT. The same table calls it "closed but
#: wakeable, i.e. done-class, non-terminal": a benched task wakes on a
#: past-due SCHEDULED: or when its intent lane switches back on, and
#: `item.dismiss` is terminal (DIP-0034). Closed-in-org is not
#: dismissed-in-ledger. Dismissing it would make the wake impossible.
#:
#: `dropped`, not `done`, for CANCELLED: `fold.was_finished()` counts only
#: "done", and cancelled work must not inflate the completion stats -- the
#: exact direction `fold.closure_kind` records every historical
#: misclassification as falling.
TERMINAL_KINDS = {"DONE": "done", "CANCELLED": "dropped"}


def _this_actor() -> str:
    """Resolve THIS machine's actor. Never a hardcoded default.

    This defaulted to "mac". Run anywhere else — and it is run on the
    chief-of-staff box every night — it appends to mac.jsonl AS mac, so two
    machines write one per-writer log with independent sequences. That is a
    guaranteed fork of the exact kind the whole design exists to prevent, and
    it produced one overnight in 1-datafund and 5-plur (same payload, different
    hash, at the same seq) which the 06:00 checklist caught.

    A per-writer log is only disjoint if exactly one writer writes it. A
    default actor silently breaks that for every machine except the one the
    default names -- and so does the hostname, which is why this resolves
    STRICTLY (owner follow-up Q2): an undeclared host raises `UndeclaredActor`
    naming identity.env and the registry. `main()` calls it once at startup.
    """
    try:
        from actor_identity import this_actor
    except ImportError:
        import importlib.util as _ilu, pathlib as _pl
        _spec = _ilu.spec_from_file_location("actor_identity", _pl.Path(__file__).resolve().parent / "actor_identity.py")
        _m = _ilu.module_from_spec(_spec); _spec.loader.exec_module(_m)
        this_actor = _m.this_actor
    return this_actor(strict=True)

def sync_state(space: Path, actor: str | None = None, dry_run: bool = False) -> dict:
    """Reconcile an already-imported task with what org says about it NOW.

    Importing new tasks is a third of the job. Org keeps moving afterwards — a
    task is closed, rescheduled, or picked up as REVIEW by nightshift — and none
    of that reached the ledger, so the projection drifted from the file it is
    meant to reproduce. Two reconciliations, each a different event because they
    mean different things:

      CLOSED  org says DONE or CANCELLED -> item.dismiss (see TERMINAL_KINDS;
              DEFERRED is closed-but-wakeable and deliberately excluded).
              NOT item.complete: the fold requires
              status == claimed before completing, so completing an unclaimed
              item is a SILENT no-op — two full passes over org-DONE tasks did
              nothing and reported success. Fabricating a claim that never
              happened to satisfy the state machine would put a lie in the audit
              trail. Dismiss is what "a human closed this" means.

      FIELDS  scheduled/deadline/state changed -> item.update carrying only the
              keys that actually differ.
    """
    import taskledger
    if taskledger.switched(space):  # the list is printed from the task ledger; tasks change through its door
        return {"dismissed": 0, "updated": 0, "switched": True}
    org_file = space / "org" / "next_actions.org"
    if not org_file.exists():
        return {"dismissed": 0, "updated": 0}
    from ledger_project_org import phase
    import org_readonly
    if org_readonly.enabled(space):
        # Phase F: the list is a read-only view. A hand edit reaches the ledger
        # only through the editor hook (`org_readonly.py hook`), never here.
        return {"dismissed": 0, "updated": 0, "readonly": True}
    if phase(space) == 1:
        from ledger.projection_state import sync_generated
        from ledger.hub import authoritative_state  # hub spaces: admission + policy (Codex re-audit, finding 2)
        return sync_generated(space, authoritative_state(space), actor or _this_actor(), dry_run)
    # File-level tags, parsed the way genesis does. Items created through the
    # adapter/ingest never recorded `filetags`, while genesis-imported ones
    # do — checkpoint-verify then compares unlike data and reports the same
    # constant as an alteration (2 items in 0-personal, 2026-08-29, differing
    # by exactly the file's :gtd:). Fill-only, same philosophy as tags below.
    file_filetags: list = []
    try:
        for _l in org_file.read_text(encoding="utf-8").splitlines()[:10]:
            if _l.startswith("#+FILETAGS:"):
                file_filetags = sorted(
                    t for t in _l.split(":", 1)[1].split(":") if t.strip())
                break
    except OSError:
        pass
    ws = SafeOrgWorkspace(); ws.load(str(org_file))
    from ledger.hub import authoritative_state  # hub spaces: admission + policy (Codex re-audit, finding 2)
    state = authoritative_state(space)
    log = None
    dismissed = updated = 0
    for node in ws.all_nodes():
        nid = node.get_property("ID")
        if not nid:
            continue
        item = state.items.get(nid)
        # A node with no ledger item is NOT this function's problem. Admission
        # is scan() + import_space(), called just above this in main(). It was
        # tempting to create here too -- an org task can sit outside the ledger
        # for hours, which is very visible now the app reads the ledger -- but
        # that would make two code paths responsible for admitting items, with
        # two ideas of which nodes qualify. The latency is a SCHEDULING problem;
        # solving it with a second creator would trade a delay for a divergence.
        if not item or item.status not in LIVE:
            continue
        if node.todo in TERMINAL_KINDS:
            if not dry_run:
                log = log or EventLog(space, actor or _this_actor())
                log.append("item.dismiss",
                           {"id": nid, "kind": TERMINAL_KINDS[node.todo],
                            "reason": f"closed as {node.todo} in next_actions.org"})
            dismissed += 1
            continue
        if node.todo not in ACTIVE:
            continue
        cur = item.payload or {}
        # title too: a heading edited in org left the projection rendering the
        # imported wording forever, which is a diff no amount of state syncing
        # would ever close.
        # TAGS SYNC FROM `shallow_tags` — the node's OWN tags — and never from
        # `node.tags`, which is the inherited set.
        #
        # The 2026-08-12 attempt used node.tags and went badly: 569 items
        # updated and 0-personal from clean to changed=46, because the projector
        # files each item under its own sections, which contribute those
        # ancestor tags AGAIN. Writing inherited tags into the payload
        # double-applies inheritance.
        #
        # That attempt concluded own tags were unavailable. They are:
        # org_workspace exposes `shallow_tags`, and genesis.py has used it since
        # the migration. Not syncing them at all left a real hole — an item
        # created through the adapter without tags could never acquire the ones
        # org shows, so 5-plur held two items tagged in org and untagged in the
        # ledger with no path to converge.
        #
        # `or None` normalises empty to absent, matching how the adapter emits
        # tags on create; without it every untagged item would diff forever
        # between [] and None.
        # ADDITIVE ONLY: fill tags in when the ledger has NONE, never rewrite
        # or remove them.
        #
        # A dry run over the real corpus found two distinct classes. Items
        # created through the adapter without tags, where org has them and the
        # ledger has None — a genuine hole, since nothing could ever fill it.
        # And items whose ledger tags are a SUPERSET of the heading's own,
        # because genesis ran under an org_workspace without `shallow_tags` and
        # fell back to the inherited set, baking ancestor tags into the payload.
        #
        # Syncing both directions would have stripped tags from 41 items to
        # "correct" that history. Removing data to satisfy a comparison is the
        # wrong trade: those tags are what the projector renders today, the
        # promoted-orphan path depends on them, and a diff is not a mandate.
        # Filling a hole is safe; rewriting history to match a checker is not.
        own = getattr(node, "shallow_tags", None)
        want = {"state": node.todo,
                "title": node.heading,
                "scheduled": str(node.scheduled or "") or None,
                "deadline": str(node.deadline or "") or None}

        # STRUCTURE. `parent`/`level` are reconciled from org like every other
        # field, because DIP-0034 settles which side wins: "org-mode (DIP-0009)
        # remains the sole source of truth for GTD task state". A ledger parent
        # that disagrees with org is stale, not authoritative.
        #
        # This was held back once for lack of that ruling. The doubt was that
        # `node.parent` is the immediate heading while genesis records the
        # nearest section, so the two might mean different things — but the
        # measured cases show genesis recording ordinary TASK parents too
        # (0-personal's org-20260702-063403 is filed under a task titled
        # "Continue: PLUR Enterprise …"), so they are the same relation, and
        # org's is the current one.
        #
        # The cost of leaving it: a stale parent makes the projector nest the
        # item under an unrelated heading, where it inherits that heading's
        # tags. 116 items in 0-personal came back carrying
        # continuation/demo/enterprise instead of their own review/strategic —
        # the same neighbour-inheritance the projector's own comment records
        # from 2026-08-10.
        parent_node = getattr(node, "parent", None)
        parent_id = (parent_node.get_property("ID")
                     if parent_node is not None else None)
        # Only ever set a parent org actually shows. Absent means top-level,
        # and clearing a recorded parent is exactly what promotes the item back
        # out of a section it no longer belongs to.
        want["parent"] = parent_id
        if node.level:
            want["level"] = node.level
        # UNION, not fill-when-empty. Filling only an absent tag list left the
        # commoner hole open: an item that HAS tags in the ledger and gains one
        # in org (a human marking something `:urgent:`) could never converge,
        # and at the Phase 1 flip — when the projection replaces the authored
        # file — that tag would simply disappear.
        #
        # Union is not the both-directions sync this deliberately rejected.
        # That one REMOVED tags, which would have stripped 39 items whose
        # ledger payloads legitimately carry ancestor tags baked in by a
        # genesis run predating `shallow_tags`. Union only adds, so those 39
        # keep every tag they hold and stay exactly as they are.
        #
        # Measured over the live corpus before changing it: 1396 items
        # identical, 39 ledger-superset (untouched), 4 org-superset (fixed),
        # 0 diverging both ways. Four items, zero collateral.
        if own is not None:
            merged = sorted({t for t in own if t} | set(cur.get("tags") or []))
            if merged and merged != sorted(cur.get("tags") or []):
                want["tags"] = merged
            # `effective_tags` MUST MOVE WITH `tags`. ledger_checkpoint's
            # fingerprint prefers effective_tags over tags, so updating one and
            # not the other makes the round-trip compare a fresh value against
            # a stale one: the restored side re-derives effective tags from the
            # projection it just parsed, the live side still reports what
            # genesis recorded, and four spaces flipped to "would NOT restore"
            # on tags that had in fact been preserved exactly.
            #
            # Sourced from `node.tags` — the INHERITED set — but ONLY when the
            # ledger records the structure that produces those tags. The
            # projector reproduces a section for an item that has a `parent`;
            # for one that does not, it renders the heading at top level with
            # its own tags and the inherited ones simply do not exist in the
            # file. Recording them anyway writes a promise the round-trip
            # cannot keep: 0-personal's org-20260814-145711 sits under
            # `* Inbox Processed … :inbox:routed:` in the authored file but has
            # parent=None level=None in the ledger (adapter-created, never
            # genesis-imported), and claiming its inherited tags flipped that
            # space to "would NOT restore" on tags the restore handled fine.
            #
            # AUTHORITATIVE, not additive — unlike `tags`. This one is derived:
            # it must equal what the projection will render, so it has to be
            # able to shrink when the previous value overreached. `tags` stays
            # additive because removing there would destroy the ancestor tags
            # 39 items legitimately carry.
            # FILETAGS ARE EXCLUDED. `node.tags` includes the file's
            # `#+FILETAGS:`, but ledger_checkpoint's fingerprint subtracts
            # filetags from both sides — so recording them here puts a tag in
            # `effective_tags` that the restored side removes, and the
            # round-trip reports an alteration on a value that matched.
            # 0-personal's org-20260831-203052 differed by exactly `gtd`, the
            # file's own filetag, on a task created minutes earlier.
            #
            # They are also per-FILE, not per-item, so they carry no
            # information about this task — which is the same reason the
            # fingerprint drops them.
            eff_now = sorted(cur.get("effective_tags") or [])
            inherited = {t for t in (node.tags or []) if t} if cur.get("parent") else set()
            eff = sorted((inherited | set(merged)) - set(file_filetags))
            if eff and eff != eff_now:
                want["effective_tags"] = eff
        if file_filetags and not (cur.get("filetags") or None):
            want["filetags"] = file_filetags
        # THE DRAWER, TOO. Only scheduled/deadline/state/tags moved before, so
        # a property set or changed in org after the item was created never
        # reached the ledger, and in a Phase 1 space the next projection put
        # the old drawer back. Authoritative, like effective_tags: the drawer
        # must equal what the projection will render. ID and CREATED are the
        # projector's own and are excluded, as genesis excludes them.
        cur_org = cur.get("org") if isinstance(cur.get("org"), dict) else {}
        props_now = {k: str(v) for k, v in (node.properties or {}).items() if k not in ("ID", "CREATED")}
        prio_now = getattr(node, "priority", None) or None
        # "org" not in cur: item was created without the org block (e.g. via
        # the adapter CLI). Without this clause, genesis never fills the gap
        # for headings with no properties and no priority -- they always match
        # the empty defaults and the condition never fires, leaving the item
        # permanently without an org block, and the projector cannot rebuild
        # its heading. (Until 2026-11-15 the claim loop also read this block to
        # tell backlog from delegations, datacore#161; assignment alone decides
        # that now -- ledger_claim.plan.)
        if "org" not in cur or props_now != {k: str(v) for k, v in (cur_org.get("properties") or {}).items()} or prio_now != (cur_org.get("priority") or None):
            want["org"] = {**cur_org, "priority": prio_now, "properties": props_now}
        # THE ASSIGNEE, WHEN A PERSON TYPED IT. A task is a delegation once it
        # is assigned (owner, 2026-11-15). The task tool sent `:ASSIGNEE:` to
        # the ledger; a line typed into the file did not, so the task stayed
        # backlog and no agent picked it up. Only a CHANGED line counts (typed,
        # retyped or removed since the ledger last saw the drawer): an
        # unchanged one is the projection's own rendering, and following it
        # would undo an assignment made in the ledger since.
        typed, seen = assignee_of(props_now), assignee_of(cur_org.get("properties"))
        held = cur.get("assignee") or None
        if typed != seen:
            if typed:
                want["assignee"] = typed
            elif held == seen:                      # the line was removed and nobody reassigned since
                want["assignee"] = None
        # NOT backfilled: a task whose unchanged line the ledger already holds
        # stays as it is. On 2026-11-16 that was 627 open tasks, 72 of them
        # addressed to an agent; starting those is the owner's decision, made
        # per task by re-saving the assignee through the task tool.
        diff = {k: v for k, v in want.items() if (cur.get(k) or None) != v}
        if not diff:
            continue
        if not dry_run:
            log = log or EventLog(space, actor or _this_actor())
            log.append("item.update", {"id": nid, **diff})
        updated += 1

    # ARCHIVED OUT OF ORG -> dismissed in the ledger, on POSITIVE EVIDENCE.
    #
    # `org-archive-subtree` (Emacs, and the GTD archive tools) moves a heading
    # into `<file>_archive.org` — a plain file move this process cannot hook,
    # and the ledger never hears about it. The item stays live in the
    # projection forever, which is drift that accumulates with every archive
    # pass and holds the Phase 1 gate shut.
    #
    # Deliberately NOT "dismiss anything missing from next_actions.org". Mere
    # absence is far too weak, and dismiss is terminal (DIP-0034). Requiring
    # the id to actually appear in an archive file makes this evidence-based —
    # we close it because we can see where it went, not because we cannot see
    # where it is. (Not a defence against half-written files: org_workspace
    # writes atomically, so those do not occur. It is a defence against a
    # mid-merge tree and against a scan bug, both of which have happened.)
    #
    # An id still present in ANY live org file is left alone: an item can be
    # archived out of next_actions.org and still be authored in inbox.org or
    # nightshift.org, and it is live work while any of them holds it.
    dismissed += _dismiss_archived(space, ws, state, log, actor, dry_run)
    return {"dismissed": dismissed, "updated": updated}


def _dismiss_archived(space, ws, state, log, actor, dry_run) -> int:
    """Close ledger items whose heading now lives in an archive file."""
    import re
    org_dir = space / "org"
    live_ids: set[str] = set()
    archived_ids: set[str] = set()

    def _ids(f: Path) -> set[str]:
        return set(re.findall(r":ID:\s*(\S+)", f.read_text(errors="replace")))

    # ARCHIVE EVIDENCE: the archive files beside the authored ones, as
    # org-archive-subtree writes them. An unreadable archive only withholds
    # evidence, which declines to close things -- the cautious direction.
    for f in sorted(org_dir.glob("*.org")):
        if not f.is_file() or "archive" not in f.name.lower():
            continue
        try:
            archived_ids |= _ids(f)
        except OSError:
            continue

    # LIVENESS: every authored org file under org/, nested ones included
    # ("an id still present in ANY live org file is left alone").
    #
    # An unreadable live file used to be `continue`d, which put its ids in
    # NEITHER set -- so an id it held that also sat in an archive was
    # dismissed, and dismiss is terminal (DIP-0034). "Treat its ids as live"
    # cannot be done id by id when the ids cannot be read, so it is done for
    # the whole pass: any live file or directory we cannot read means no
    # archived-dismissal this run. Found by the Lean model
    # (DatacoreSpec/LedgerSeal.lean, ingest_*), replayed 2026-09-23.
    unreadable: list[str] = []
    for dirpath, dirnames, filenames in os.walk(
            org_dir, onerror=lambda exc: unreadable.append(str(exc))):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.endswith(".org") or "archive" in name.lower():
                continue
            if "archive" in Path(dirpath).relative_to(org_dir).as_posix().lower():
                continue
            try:
                live_ids |= _ids(Path(dirpath) / name)
            except OSError as exc:
                unreadable.append(f"{name}: {exc}")
    if unreadable:
        return 0

    closed = 0
    for nid in sorted(archived_ids - live_ids):
        item = state.items.get(nid)
        if not item or item.status not in LIVE:
            continue
        if not dry_run:
            log = log or EventLog(space, actor or _this_actor())
            log.append("item.dismiss", {
                "id": nid, "kind": "housekeeping",
                "reason": "archived out of next_actions.org"})
        closed += 1
    return closed

ORG_FILES = ("inbox.org", "next_actions.org")


@serialized
def ensure_ids(space: Path, adapter: Path | None = None) -> str:
    """Prepare IDs with this runtime's adapter, preserving files on failure.

    The optional historical argument may identify this adapter only. The data
    checkout is storage, not a source of executable runtime dependencies.
    """
    from argparse import Namespace
    import org_workspace_adapter
    installed = (LIB / 'org_workspace_adapter.py').resolve()
    if (adapter is not None and Path(adapter).resolve() != installed
            or Path(org_workspace_adapter.__file__).resolve() != installed):
        raise ValueError('ID preparation requires the matching installed core adapter')
    import org_readonly
    names = ('inbox.org',) if org_readonly.enabled(space) else ORG_FILES  # phase F: the list is read-only
    files = [space / 'org' / name for name in names
             if (space / 'org' / name).exists()]
    # Validate the complete identity namespace before changing any file. A
    # workspace per file hides collisions and lets ingestion conflate tasks.
    # One pair is NOT a collision -- see _projected_duplicates.
    projected = _projected_duplicates(space, files)
    ws = SafeOrgWorkspace()
    for f in files:
        # When the generated file reproduces ids the authored one still holds,
        # the two cannot share an index this run. Each file is still validated
        # against ITSELF, which is what catches a real duplicate.
        (SafeOrgWorkspace() if projected else ws).load(f)
    touched = []
    for f in files:
        result = org_workspace_adapter.cmd_ensure_ids(Namespace(file=str(f)))
        if not isinstance(result, dict) or result.get('error'):
            raise RuntimeError('ID preparation was refused')
        check = SafeOrgWorkspace() if projected else ws
        check.load(str(f))
        # EVERY heading, not every task. The projection's `snapshot()` refuses a
        # file with any un-identified heading, so a plain `* Someday` that this
        # check waved through bricked the space's cycle with an error naming a
        # remedy that could not work (see cmd_ensure_ids).
        if any(node.path.resolve() == f.resolve() and not node.id()
               for node in check.all_nodes()):
            raise RuntimeError('ID preparation did not persist every heading identity')
        touched.append(f'{f.name}:ok')
    return " ".join(touched) + (f' ({len(projected)} projected)' if projected else '') or "no org files"


def _ensure_ids_for_all(spaces, dry_run=False):
    """Acquire the org-transaction lock once and prepare IDs for all spaces.

    Each space gets its own isolated sub-transaction so that a failure in
    one does not roll back changes already committed for an earlier space.
    The file lock is held across all spaces, eliminating the per-space
    contention that caused spurious ``TimeoutError`` failures since
    2026-11-25 when a concurrent process (e.g. a ``gtd_hygiene.py``
    subprocess) acquired the lock between spaces.

    Returns a dict mapping failed spaces to their exception.
    """
    from org_transaction import _current, Transaction, journal_path, recover as _recover
    path = journal_path()
    failures = {}
    with file_lock(path, timeout=120):
        _recover(path)
        for space in spaces:
            if dry_run:
                continue
            # Each space runs inside its own sub-transaction so that a
            # failure in one does not strand a half-written journal for
            # the next, and does not roll back earlier successes.
            inner = Transaction(path)
            token = _current.set(inner)
            try:
                ensure_ids(space)  # @serialized short-circuits: _current is set
                inner.commit()
            except Exception as exc:
                failures[space] = exc
                if inner.started:
                    try:
                        _recover(path)
                    except Exception:
                        pass
            finally:
                _current.reset(token)
    return failures


def _projected_duplicates(space: Path, files: list[Path]) -> set[str]:
    """Ids the GENERATED file reproduces from the ledger while inbox.org still holds them.

    A capture written into org/inbox.org is admitted to the ledger by the
    adapter (cmd_add emits item.create for every heading it writes), and in a
    Phase 1 space the projector then renders that item into the GENERATED
    org/next_actions.org under the same :ID:. Two files, one id, by
    construction -- and the namespace check refused the whole space for it,
    which stopped the hourly cycle for EVERY space on the host: nightshift on
    2026-09-18 from 10:25Z, and 0-personal the morning before.

    That refusal is right for two AUTHORED files, where one id in two places
    means two tasks claiming to be the same work. It is wrong for an id the
    ledger itself put in the generated file, which is why the pair is allowed
    only when all three hold: the space is Phase 1, the id is in the ledger,
    and one of the two files is the generated one. Anything else still refuses.
    """
    import re
    if len(files) < 2 or (space / '.datacore' / 'ledger-phase').exists() is False:
        return set()
    try:
        if (space / '.datacore' / 'ledger-phase').read_text().strip() != '1':
            return set()
    except OSError:
        return set()
    generated = space / 'org' / ORG_FILES[1]
    if generated not in files:
        return set()
    seen: dict[str, set[str]] = {}
    for f in files:
        try:
            ids = re.findall(r'^\s*:ID:\s*(\S+)\s*$', f.read_text(encoding='utf-8', errors='replace'), re.M)
        except OSError:
            return set()
        for identity in ids:
            seen.setdefault(identity, set()).add(f.name)
    shared = {i for i, names in seen.items() if len(names) > 1 and generated.name in names}
    if not shared:
        return set()
    from ledger.fold import fold
    from ledger.log import read_events
    from ledger.hub import authoritative_state  # hub spaces: admission + policy (Codex re-audit, finding 2)
    known = set(authoritative_state(space).items)
    return {i for i in shared if i in known}


def _default_root() -> Path:
    """Root from DATACORE_ROOT, then ~/Data — NEVER from this file's location.

    Scheduled runs execute from a second checkout (~/.datacore/v2-runner) that
    holds no spaces. Derived from __file__, this swept zero spaces and printed
    "imported 0 task(s) across 0 space(s); 0 space(s) failed" — exit 0, contract
    green, and the org->ledger reconciliation silently not happening. Caught by
    running it in a cron-like environment instead of from a shell in ~/Data.
    """
    import os
    return Path(os.environ.get("DATACORE_ROOT", str(Path.home() / "Data")))


def _notify_daemon(root: Path) -> None:
    """POST ledger.sweep.complete to the daemon (best-effort).

    If the daemon is not running, the port file is absent, or the POST fails
    for any reason, the error is logged but the sweep exit code is unaffected.
    Callers never see an exception from this function.
    """
    import urllib.error
    import urllib.request
    port_file = Path.home() / ".datacore" / "app" / "datacored.port"
    token_file = Path.home() / ".datacore" / "app" / "datacored.token"
    try:
        port = int(port_file.read_text().strip())
        token = token_file.read_text().strip()
    except Exception:
        return  # daemon not running or files absent; nothing to notify
    url = f"http://127.0.0.1:{port}/org/ledger-sweep/notify"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        from secret_http import urlopen
        with urlopen(req, timeout=5, allow_loopback=True):
            pass
        print("notified daemon: ledger.sweep.complete")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            # The daemon is running but has no such route — the live-refresh
            # feature simply is not deployed in this build. Saying "skipped:
            # 404" on every sweep reads like a fault; it is an absent
            # optional feature, and the sweep itself succeeded.
            print("daemon has no ledger-sweep notify route (optional "
                  "live-refresh not deployed) — sweep unaffected")
        else:
            print(f"daemon notify skipped: HTTP {exc.code}")
    except Exception as exc:  # noqa: BLE001
        print(f"daemon notify skipped: {exc}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=_default_root())
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    # IDENTITY AT STARTUP (owner follow-up Q2): every admission and every
    # reconciliation below appends as this host's declared actor. Resolve it
    # once, strictly, before touching any space -- an undeclared host is
    # refused here instead of sweeping every space and failing at each append.
    try:
        actor = _this_actor()
    except RuntimeError as exc:
        if type(exc).__name__ != "UndeclaredActor":
            raise
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2

    # Every top-level space, however many digits its number has (SPC-9: the
    # eleventh space is `10-…`, which the old `[0-9]-*` glob never matched),
    # plus any declared only by its marker. The glob also follows the links of
    # the phase-1 cycle's view root, which discovery deliberately does not.
    from spaces import LEGACY_GLOB, discover_spaces
    found = {p for p in args.root.glob(LEGACY_GLOB) if p.name.partition("-")[0].isdigit()}
    try:
        found |= {s.path for s in discover_spaces(args.root) if s.path.parent == args.root}
    except (OSError, ValueError):
        pass                                # the glob alone is the old behaviour
    spaces = sorted(p for p in found if (p / "org").is_dir())
    # Sweeping nothing is not a successful sweep.
    if not spaces:
        print(f"ERROR: no spaces with org/ under {args.root} — refusing to report success")
        return 2

    total_new = 0
    failures = 0
    id_failures = {}
    if not args.dry_run:
        id_failures = _ensure_ids_for_all(spaces)
    for space in spaces:
        try:
            import org_readonly
            if org_readonly.enabled(space):
                if space in id_failures:
                    raise id_failures[space]
                pending = org_readonly.hook(space, quiet=True, out=lambda _line: None)
                print(f"{space.name:14} read-only lists (phase F): "
                      + ("no hand edit" if pending == 0 else
                         f"hand edit waiting for `org_readonly.py hook --space {space} --apply`"))
                continue
            if space in id_failures:
                raise id_failures[space]
            before = scan(space)
            new = len(before.importable)
            if new and not args.dry_run:
                # ADMIT UNDER THIS HOST'S ACTOR, never the shared `genesis`.
                #
                # DIP-0046 §151: "One writer per file. Enforced by filename
                # (<actor>.jsonl)." That is what makes (actor, seq) identify
                # exactly one event forever. `genesis` was the right actor for
                # a one-shot migration run once, on one machine; this sweep
                # runs HOURLY ON EVERY HOST, so leaving the default made two
                # machines increment independent counters into the same
                # genesis.jsonl and produce different events under the same
                # seq the moment they both saw a new task before syncing.
                #
                # That is the fork this session resolved three times by hand
                # (5-plur seq 561, 0-personal seq 918-927, 5-plur seq 568) —
                # not bad luck, a shared writer. Per-host actors cannot
                # collide, so the class ends here rather than being detected
                # again by resolve_ledger_conflicts' ForkError guard.
                import_space(space, actor=actor)
            total_new += new
            sy = sync_state(space, actor=actor, dry_run=args.dry_run)
            # ORPHANS ARE A LEDGER FAILURE, so the sweep closes them rather
            # than letting them accumulate for a human to find. Confirmation
            # needs TWO sweeps an hour apart (see confirm_and_dismiss): one
            # scan cannot tell a deleted heading from a tree mid-merge, two
            # can, because transients do not survive the gap.
            orph = confirm_and_dismiss(space, time.time(),
                                       execute=not args.dry_run)
            sy["dismissed"] += orph.get("dismissed", 0)
            if orph.get("refused") and not orph["refused"].startswith("phase-1"):
                print(f"{space.name:14} ORPHAN SWEEP REFUSED — {orph['refused']}")
            drift = new or sy["dismissed"] or sy["updated"]
            flag = "  <-- DRIFT" if drift else ""
            print(f"{space.name:14} new={new:4d} closed={sy['dismissed']:3d} "
                  f"updated={sy['updated']:3d} known={len(before.already_present):4d}{flag}")
        except Exception as exc:  # noqa: BLE001 - one bad space must not stop the sweep
            failures += 1
            print(f"{space.name:14} FAILED: {type(exc).__name__}: {exc}")

    verb = "would import" if args.dry_run else "imported"
    print(f"\n{verb} {total_new} task(s) across {len(spaces)} space(s); {failures} space(s) failed")
    if not args.dry_run:
        _notify_daemon(args.root)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
