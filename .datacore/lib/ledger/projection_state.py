"""Three-way reconciliation between authored edits, a local base and the ledger.

A generated file is a cache. Its unchanged fields must never be fed back into
newer ledger state. The base is local and disposable, but absence is not proof
that a conflicting file is authoritative: bootstrap requires agreement.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import tempfile
import time

from .genesis import body_text, task_payload
from .edits import EditConflict, merge_values, conditional_payload, require_edit_protocol, strict_equal
from .projector import GENERATED_HEADER, project

STATE = Path('.datacore/state/projection/last-rendered.json')
FIELDS = ('title', 'state', 'scheduled', 'deadline', 'tags', 'effective_tags', 'parent', 'level', 'org', 'created')


ProjectionConflict = EditConflict


_reviewed = ContextVar('reviewed_ledger_roots', default=None)


@contextmanager
def reviewed_state(roots):
    """Bind an explicit review to the ledger version used to plan its edits."""
    token = _reviewed.set(roots)
    try:
        yield
    finally:
        _reviewed.reset(token)


def _preamble(text):
    lines = []
    for line in text.splitlines():
        if re.match(r'^\*+ ', line):
            break
        if line in GENERATED_HEADER.splitlines() or line.startswith(('# Generated from ', '#+SEQ_TODO:', '#+TODO:')):
            continue
        if line.strip():
            lines.append(line)
    return lines


def snapshot(text, space):
    """Full editable task fields; reject ambiguous IDs instead of deduplicating."""
    from org_literal import require_resolved_source
    require_resolved_source(text)
    from org_workspace import OrgWorkspace
    from org_workspace._vendor.orgparse import loads
    # Inspect parsed property IDs before OrgWorkspace's duplicate repair.
    # ID-shaped strings in examples/source blocks are ordinary body text.
    ids = [node.get_property('ID') for node in loads(text)[1:] if node.get_property('ID')]
    if any(count > 1 for count in Counter(ids).values()):
        raise ProjectionConflict('duplicate Org IDs; preserve the file and resolve them first')
    with tempfile.TemporaryDirectory(prefix='projection-read-') as directory:
        path = Path(directory) / 'snapshot.org'
        path.write_text(text, encoding='utf-8')
        ws = OrgWorkspace()
        ws.load(path)
        result = {}
        for node in ws.all_nodes():
            identity = node.get_property('ID')
            if not identity:
                raise ProjectionConflict('heading without ID; ingest before projecting')
            payload = task_payload(node, space, '1970-01-01', 'genesis_fallback')
            # Verification must notice content a renderer would strip -- with
            # one exception, because it is not content: an EMPTY :LOGBOOK:
            # drawer, which Emacs writes by itself on any TODO state change.
            # Left in, it makes the authored file differ from the projection by
            # two lines nobody typed, and the three-way merge has no way to
            # resolve that: one closed task stopped 0-personal's ingest on every
            # cycle (2026-09-16). A logbook with entries in it is data and is
            # compared as before.
            from .projector import _clean_title_and_tags, strip_empty_logbook
            payload['org']['body'] = strip_empty_logbook(body_text(node).rstrip())
            # Read the heading as the projector will WRITE it. A tag block the
            # parser cannot read (one hyphen voids it) stays inside the title
            # with no tags; the projector splits it out and replaces the bad
            # characters. Compared raw, the file and the ledger's rendering of
            # an untouched item differ, and for an item the base has not seen
            # yet the merge calls that a concurrent edit on every cycle.
            title, tags = _clean_title_and_tags(payload['title'], payload['tags'])
            if (title, tags) != (payload['title'], payload['tags']):
                payload['effective_tags'] = sorted(set(payload['effective_tags']) | set(tags))
                payload['title'], payload['tags'] = title, tags
            created = node.get_property('CREATED')
            if created:
                created = re.sub(r'^\[(\d{4}-\d{2}-\d{2})(?: [A-Za-z]{3})?\]$', r'\1', str(created))
            payload['created'] = created or None
            result[identity] = {key: payload.get(key) for key in FIELDS}
    return {'items': result, 'preamble': _preamble(text)}


def load_base(space):
    path = Path(space) / STATE
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ProjectionConflict('unreadable projection base; preserve it for recovery') from exc
    if (not isinstance(document, dict) or document.get('version') != 1
            or not isinstance(document.get('text'), str)
            or document.get('sha256') != hashlib.sha256(document['text'].encode()).hexdigest()):
        raise ProjectionConflict('invalid projection base; preserve it for recovery')
    return snapshot(document['text'], Path(space).name)


def base_document(text):
    return json.dumps({'version': 1, 'text': text,
                       'sha256': hashlib.sha256(text.encode()).hexdigest()}, ensure_ascii=False) + '\n'


_changes = merge_values


def edit_strict(space):
    """True iff the space runs ledger-edit-protocol 2 (owner follow-up Q3).

    Under protocol 2 every comparison here that decides WHETHER a field
    changed is type-strict -- canonical JSON bytes, the same test
    `edits.merge_values(strict=True)` applies -- so an authored edit from 1 to
    True is proposed rather than read as "unchanged" and lost before it ever
    reaches `conditional_payload`. Under 1, or with no/an unknown protocol
    file, Python `==` is kept and nothing changes.
    """
    try:
        return require_edit_protocol(space) == 2
    except EditConflict:
        return False


def _same(a, b, strict):
    return strict_equal(a, b) if strict else a == b


def changed_fields(fields, existing, *, strict=False):
    """The entries of `fields` whose value differs from `existing`'s."""
    return {key: value for key, value in fields.items() if not _same(value, existing.get(key), strict)}


def reconcile(space, current_text, proposed_text):
    strict = edit_strict(space)
    current, remote = snapshot(current_text, Path(space).name), snapshot(proposed_text, Path(space).name)
    base = load_base(space)
    if base is None:
        # Existing local fields must agree before a derived cache can establish
        # its first base. Extra remote items are safe additions.
        for identity, fields in current['items'].items():
            if not _same(remote['items'].get(identity), fields, strict):
                raise ProjectionConflict('no projection base and Org/ledger differ; reconciliation required')
        return remote
    base = _repair_stale_base(space, base, current, remote, strict)
    return _changes(base, current, remote, strict=strict)


REPAIRS = Path('.datacore/state/projection/base-repairs.jsonl')


def _repair_stale_base(space, base, current, remote, strict):
    """Repair the ancestor for items the base cannot speak for; leave the rest alone.

    Ingest admits a capture to the ledger without moving the base, so the base
    can lack an item the file and the ledger both hold, or still hold one the
    file has moved past. If the ledger's copy has since moved on, the merge
    reads the difference as a concurrent edit and refuses it on every cycle
    (0-personal, 578 failures 2026-10-02..26). Only for those items does the
    ledger win:
      - in file and ledger, not in base, copies differ: the file's copy becomes
        the ancestor, so the ledger's newer rendering is taken;
      - in base and ledger, not in file, ledger changed it since the base: it
        leaves the ancestor, so it comes back as the ledger has it;
      - in base and file, not in the ledger's projection: the ledger dismissed
        or archived it, so the projection no longer renders it. The base is
        aligned with the file, so the merge accepts the removal instead of
        raising EditConflict("concurrent removal") on every cycle.
    A capture (not in the ledger) stays a local addition and waits for ingest;
    a deletion of an item the ledger did not change keeps its refusal. Adopting
    the whole file as the base (Winston's pod fix 6fc982f8) erased captures and
    resurrected deletions. Each repair is appended to base-repairs.jsonl so the
    owner can see which items followed the ledger.
    """
    items = dict(base['items'])
    repaired = []
    for identity in current['items'].keys() & remote['items'].keys() - items.keys():
        if not _same(current['items'][identity], remote['items'][identity], strict):
            items[identity] = current['items'][identity]
            repaired.append((identity, 'base lacked it; ledger copy taken'))
    for identity in items.keys() & remote['items'].keys() - current['items'].keys():
        if not _same(items[identity], remote['items'][identity], strict):
            del items[identity]
            repaired.append((identity, 'file lacked it; ledger copy restored'))
    # Case 3: in base and file, not in projection — the projection removed it
    # (e.g. the item was dismissed or archived in the ledger).  The merge sees
    # base≠current and remote=absent and raises EditConflict("concurrent
    # removal"), crashing the whole space's ingest every cycle (0-personal,
    # 578 failures 2026-10-02..26 and again 2026-11-23).  Align the base with
    # the file so merge_values sees base==current and accepts the removal.
    for identity in items.keys() & current['items'].keys() - remote['items'].keys():
        if not _same(items[identity], current['items'][identity], strict):
            items[identity] = current['items'][identity]
            repaired.append((identity, 'in base and file, not in projection; projection removal taken'))
    if not repaired:
        return base
    try:
        path = Path(space) / REPAIRS
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as stream:
            at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            for identity, action in sorted(repaired):
                stream.write(json.dumps({'at': at, 'id': identity, 'action': action}) + '\n')
    except OSError:
        pass  # the record is a courtesy; the merge must not fail on it
    return {**base, 'items': items}


def guard_projection(space, current_text, proposed_text):
    if current_text is None:
        return
    if Counter(_preamble(current_text)) - Counter(_preamble(proposed_text)):
        raise ProjectionConflict('projection would remove authored preamble content')
    merged = reconcile(space, current_text, proposed_text)
    proposed = snapshot(proposed_text, Path(space).name)
    if not _same(merged, proposed, edit_strict(space)):
        raise ProjectionConflict('authored changes are not represented in the ledger; ingest first')


def sync_generated(space, state, actor, dry_run=False, current_text=None):
    """Plan all changes before emitting; stale unchanged projection fields are inert.

    `current_text` is the list to reconcile; by default the file on disk. The
    read-only lists of phase F (org_readonly) pass the ledger's own rendering
    with one adapter edit applied, so a hand edit in the file never rides along.
    """
    from .log import EventLog, read_events
    from .fold import fold
    expected = _reviewed.get()
    if expected is not None and expected.get(str(Path(space).resolve())) != state.state_root():
        raise ProjectionConflict('reviewed ledger state changed; rebuild the decision board')
    target = Path(space) / 'org/next_actions.org'
    from_file = current_text is None
    if from_file:
        current_text = target.read_text(encoding='utf-8')
    proposed = project(state, space=Path(space).name, as_of=time.time()).text
    # Compare against what would actually be WRITTEN, not the intermediate.
    # project() emits no in-buffer settings; ledger_project_org._with_org_header
    # puts the authored `#+` lines back, and it is that text which lands on
    # disk. Reconciling against the header-less intermediate meant a file
    # carrying `#+FILETAGS: :gtd:` disagreed with the ledger on every item that
    # inherited the tag -- 46 of 0-personal's differences were this alone, and
    # reconciliation had no way to converge.
    try:
        from ledger_project_org import _with_org_header
        proposed = _with_org_header(Path(space), target, proposed, remember=False)
    except Exception:  # noqa: BLE001 - comparing the intermediate is the old behaviour
        pass
    merged = reconcile(space, current_text, proposed)
    live = snapshot(proposed, Path(space).name)
    strict = edit_strict(space)
    updates, dismissals = [], []
    for identity, fields in merged['items'].items():
        if identity not in live['items']:
            # A heading the file holds that the projector does not render.
            # If it is known to the ledger (e.g. dismissed past the retention
            # window), the file has a stale copy -- drop it so the merge does
            # not re-introduce an item the projector already stopped rendering.
            # Without this, a dismissed item blocks the space's ingest every
            # hour because the file is never cleaned up while ingest fails.
            if identity in state.items:
                import sys
                item = state.items[identity]
                print(f'  stale heading {identity} ({item.status}): '
                      f'{(item.payload or {}).get("title", "?")[:100]}; '
                      f'in file but not rendered by projector — dropping',
                      file=sys.stderr)
                continue
            raise ProjectionConflict('new heading is not admitted to the ledger; ingest first')
        existing = live['items'][identity]
        changed = changed_fields(fields, existing, strict=strict)
        if not changed:
            continue
        if 'created' in changed:
            raise ProjectionConflict('CREATED edit requires explicit ledger provenance reconciliation')
        item = state.items[identity]
        if item.status == 'dismissed':
            # A dismissed item reopened or edited in org: the file wants a
            # change the ledger refuses because the item is terminal (DIP-0034).
            # One such item must not block the entire space's ingest every hour
            # (0-personal, 2026-11-22). Skip it; the human who reopened it
            # must reconcile it in the ledger explicitly.
            import sys
            print(f'  skipping dismissed item {identity}: would change '
                  f'{sorted(changed.keys())}; reconcile explicitly in the ledger',
                  file=sys.stderr)
            continue
        terminal = changed.get('state') in ('DONE', 'CANCELLED')
        if terminal:
            kind = 'done' if changed.pop('state') == 'DONE' else 'dropped'
        if changed:
            updates.append(conditional_payload(item, changed, version=2 if strict else 1))
        if terminal:
            # The dismissal's precondition is READ after the update lands, not
            # predicted from it. A dismissal pins the item's ENTIRE payload, and
            # `item.payload + changed` is only a guess at what the update will
            # produce -- `update_payload` merges the `org` sub-dict key by key
            # rather than replacing it, so the guess is wrong whenever an org
            # field the update does not mention is already present. The refusal
            # then reads "item content changed before dismissal" about a change
            # this same call had just made: nightshift 2026-09-17 20:40Z, where
            # the retained conflict stopped 5-plur projecting at all.
            dismissals.append((identity, kind))
    removed = set(live['items']) - set(merged['items'])
    if removed:
        # Items in the projection but not in the merged result: the file
        # deleted them without archival evidence. Warn per item instead of
        # crashing the whole space (0-personal, 2026-11-22). Active items
        # moved to another org file (e.g. inbox.org) need GTD processing,
        # not a blocked ingest.
        import sys
        for identity in sorted(removed):
            item = state.items.get(identity)
            title = (item.payload or {}).get('title', '?') if item else '?'
            status = item.status if item else 'unknown'
            print(f'  removed heading {identity} ({status}): {title[:100]}; '
                  f'missing from file, still in ledger',
                  file=sys.stderr)
    if not dry_run:
        log = EventLog(space, actor)
        appended = []

        def _emit(kind, payload):
            event = log.append(kind, payload)
            appended.append((payload['id'], event.hash))
            if expected is not None:
                from .hub import authoritative_state  # hub spaces: admission + policy (Codex re-audit, finding 2)
                item = authoritative_state(space).items[payload['id']]
                if event.hash in item.edit_conflicts:
                    raise ProjectionConflict('concurrent ledger edit refused the reviewed decision; reconcile its retained event')

        for payload in updates:
            _emit('item.update', payload)
        for identity, kind in dismissals:
            from .hub import authoritative_state  # hub spaces: admission + policy (Codex re-audit, finding 2)
            current_item = authoritative_state(space).items[identity]
            _emit('item.dismiss', conditional_payload(current_item, {
                'kind': kind, 'reason': 'authored terminal transition in generated Org'}, terminal=True,
                version=2 if strict else 1))
        if appended and from_file:
            # Only the file can become the common ancestor. A caller's text
            # (org_readonly's scratch) is not on disk; the projection that
            # follows moves the base when it writes.
            _advance_base(space, current_text, appended)
    return {'dismissed': len(dismissals), 'updated': len(updates)}


def _advance_base(space, current_text, appended):
    """After the file's changes are IN the ledger, the file is the common ancestor.

    The base (last-rendered.json) used to move only when a projection wrote it.
    So a property written twice between two projections -- which is what every
    nightshift task does to NIGHTSHIFT_ATTEMPT, `pending:` at start and the
    outcome at finish -- met a base still holding the value from BEFORE the
    first write: base absent, file `unknown:`, ledger `pending:`. The merge read
    the run's own first write as someone else's and refused the second:
    "concurrent edit at items.<id>.org.properties.NIGHTSHIFT_ATTEMPT". Every task
    of the 2026-09-17 06:00Z run failed that way, and task 1 of the 16:18Z run.

    Advancing is sound only when the ledger ACCEPTED every change. If any event
    was retained as an edit conflict, the file still holds a value the ledger
    refused, and making it the base would let the next projection overwrite
    that authored edit silently. Then the base stays where it was, and the
    conflict surfaces as it always has.
    """
    from .fold import fold
    from .log import read_events
    if load_base(space) is None:
        return  # no base yet: its first adoption is the projector's decision, not this one's
    from .hub import authoritative_state  # hub spaces: admission + policy (Codex re-audit, finding 2)
    items = authoritative_state(space).items
    if any(event_hash in (items[identity].edit_conflicts or {}) for identity, event_hash in appended):
        return
    path = Path(space) / STATE
    document = base_document(current_text)
    import org_transaction
    if org_transaction._current.get() is not None:
        # Inside the caller's serialized transaction (update_task and
        # sync_state both hold one): a later failure rolls the base back
        # together with the Org write it describes.
        org_transaction.write_org_text(path, document)
        return
    import os
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.last-rendered.')
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(document)
    os.replace(tmp, path)
