"""AST-level 3-way Org-mode tree merge keyed by :ID: with conflict reporting."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

_HEADING_RE = re.compile(r"^(\*+)\s+(.*)$")
_PLANNING_RE = re.compile(r"^\s*(?:SCHEDULED|DEADLINE|CLOSED):")
_PROP_RE = re.compile(r"^:([A-Za-z0-9_+-]+):\s*(.*)$")
_TODO_RE = re.compile(r"^(TODO|NEXT|WAITING|REVIEW|DONE|DEFERRED|CANCELLED)\s+(.*)$")
_TAGS_RE = re.compile(r"^(.*?)\s+(:[A-Za-z0-9_@#%:]+:)\s*$")
_MISSING = "\x00__MISSING__"


@dataclass(frozen=True)
class OrgNode:
    node_id: str
    stars: str
    heading: str
    properties: dict[str, str] = field(default_factory=dict)
    body: tuple[str, ...] = ()
    planning: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeConflict:
    node_id: str
    field: str
    base: str
    ours: str
    theirs: str


def _parse_drawer(lines: list[str], start: int) -> tuple[dict[str, str], int]:
    """Parse a :PROPERTIES: drawer immediately at `start`; return ({}, start) if unclosed."""
    props: dict[str, str] = {}
    last_key: str | None = None
    for idx in range(start + 1, len(lines)):
        raw = lines[idx]
        stripped = raw.strip()
        if stripped == ":END:":
            return props, idx + 1
        pm = _PROP_RE.match(stripped)
        if pm:
            last_key = pm.group(1)
            props[last_key] = pm.group(2)
        elif last_key is not None:
            props[last_key] = f"{props[last_key]}\n{raw}"
    return {}, start


def _parse_single(lines: list[str], anon_counts: dict[tuple[str, str], int]) -> OrgNode:
    m = _HEADING_RE.match(lines[0])
    stars, heading = (m.group(1), m.group(2)) if m else ("*", lines[0])
    idx = 1
    planning: list[str] = []
    while idx < len(lines) and _PLANNING_RE.match(lines[idx]):
        planning.append(lines[idx])
        idx += 1
    props: dict[str, str] = {}
    if idx < len(lines) and lines[idx].strip() == ":PROPERTIES:":
        props, idx = _parse_drawer(lines, idx)
    body = tuple(lines[idx:])
    nid = props.get("ID")
    if not nid:
        key = (stars, heading)
        occ = anon_counts.get(key, 0)
        anon_counts[key] = occ + 1
        nid = f"__anon:{stars}:{heading}#{occ}"
    return OrgNode(node_id=nid, stars=stars, heading=heading, properties=props, body=body, planning=tuple(planning))


def _split_preamble(text: str) -> tuple[str, list[str]]:
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if _HEADING_RE.match(line):
            return "\n".join(lines[:idx]), lines[idx:]
    return "\n".join(lines), []


def parse_org_nodes(text: str) -> dict[str, OrgNode]:
    """Parse top-level Org headings into an ordered `:ID:`-keyed AST map."""
    _, body_lines = _split_preamble(text)
    chunks: list[list[str]] = []
    for line in body_lines:
        if _HEADING_RE.match(line):
            chunks.append([line])
        elif chunks:
            chunks[-1].append(line)
    anon_counts: dict[tuple[str, str], int] = {}
    nodes = [_parse_single(chunk, anon_counts) for chunk in chunks]
    return {n.node_id: n for n in nodes}


def _clean(val: str) -> str:
    return "" if val == _MISSING else val


def _merge_scalar(nid: str, fname: str, b: str, o: str, t: str, conflicts: list[MergeConflict]) -> str:
    if o == t or t == b:
        return o
    if o == b:
        return t
    conflicts.append(MergeConflict(node_id=nid, field=fname, base=_clean(b), ours=_clean(o), theirs=_clean(t)))
    return o


def _split_heading(heading: str) -> tuple[str, str, list[str]]:
    tags: list[str] = []
    rest = heading
    tm = _TAGS_RE.match(rest)
    if tm:
        rest = tm.group(1).rstrip()
        tags = [t for t in tm.group(2).split(":") if t]
    sm = _TODO_RE.match(rest)
    todo, title = (sm.group(1), sm.group(2)) if sm else ("", rest)
    return todo, title, tags


def _merge_tags(b: list[str], o: list[str], t: list[str]) -> list[str]:
    b_set, t_set = set(b), set(t)
    kept = [x for x in o if x in t_set or x not in b_set]
    added_t = [x for x in t if x not in b_set and x not in kept]
    return kept + added_t


def _three_way_value(b: str, o: str, t: str) -> tuple[str, bool]:
    if o == t or t == b:
        return o, False
    if o == b:
        return t, False
    return o, True


def _merge_heading(nid: str, b: str, o: str, t: str, conflicts: list[MergeConflict]) -> str:
    if o == t or t == b:
        return o
    if o == b:
        return t
    bt, b_title, b_tags = _split_heading(b)
    ot, o_title, o_tags = _split_heading(o)
    tt, t_title, t_tags = _split_heading(t)
    todo, todo_bad = _three_way_value(bt, ot, tt)
    title, title_bad = _three_way_value(b_title, o_title, t_title)
    if todo_bad or title_bad:
        conflicts.append(MergeConflict(node_id=nid, field="heading", base=b, ours=o, theirs=t))
        return o
    tags = _merge_tags(b_tags, o_tags, t_tags)
    core = f"{todo} {title}".strip() if todo else title
    return f"{core} :{':'.join(tags)}:" if tags else core


def _merge_props(nid: str, b: dict[str, str], o: dict[str, str], t: dict[str, str], conflicts: list[MergeConflict]) -> dict[str, str]:
    keys = list(dict.fromkeys([*b.keys(), *o.keys(), *t.keys()]))
    out: dict[str, str] = {}
    for k in keys:
        val = _merge_scalar(nid, f"prop:{k}", b.get(k, _MISSING), o.get(k, _MISSING), t.get(k, _MISSING), conflicts)
        if val != _MISSING:
            out[k] = val
    return out


def _edit_hunks(base: tuple[str, ...], side: tuple[str, ...]) -> list[tuple[int, int, tuple[str, ...]]]:
    sm = difflib.SequenceMatcher(None, base, side, autojunk=False)
    return [(i1, i2, side[j1:j2]) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]


def _hunks_overlap(a: tuple[int, int, tuple[str, ...]], b: tuple[int, int, tuple[str, ...]]) -> bool:
    a1, a2, ar = a
    b1, b2, br = b
    if a1 == b1 and a2 == b2 and ar == br:
        return False
    return a1 < b2 and b1 < a2 or (a1 == a2 == b1 == b2)


def _three_way_lines(b: tuple[str, ...], o: tuple[str, ...], t: tuple[str, ...]) -> tuple[str, ...] | None:
    oh, th = _edit_hunks(b, o), _edit_hunks(b, t)
    for a in oh:
        for c in th:
            if _hunks_overlap(a, c):
                return None
    combined = sorted(set(oh + th), key=lambda h: (h[0], h[1]))
    out: list[str] = []
    pos = 0
    for i1, i2, repl in combined:
        if i1 < pos:
            return None
        out.extend(b[pos:i1])
        out.extend(repl)
        pos = i2
    out.extend(b[pos:])
    return tuple(out)


def _merge_body(nid: str, b: tuple[str, ...], o: tuple[str, ...], t: tuple[str, ...], conflicts: list[MergeConflict]) -> tuple[str, ...]:
    if o == t or t == b:
        return o
    if o == b:
        return t
    merged = _three_way_lines(b, o, t)
    if merged is not None:
        return merged
    conflicts.append(MergeConflict(node_id=nid, field="body", base="\n".join(b), ours="\n".join(o), theirs="\n".join(t)))
    return o


def _merge_planning(
    nid: str, b: tuple[str, ...], o: tuple[str, ...], t: tuple[str, ...], conflicts: list[MergeConflict]
) -> tuple[str, ...]:
    if o == t or t == b:
        return o
    if o == b:
        return t
    conflicts.append(MergeConflict(node_id=nid, field="planning", base="\n".join(b), ours="\n".join(o), theirs="\n".join(t)))
    return o


def _render_prop(k: str, v: str) -> str:
    if not v or v.startswith("\n"):
        return f":{k}:{v}"
    return f":{k}: {v}"


def _render_node(node: OrgNode) -> str:
    lines = [f"{node.stars} {node.heading}"]
    lines.extend(node.planning)
    if node.properties:
        lines.append(":PROPERTIES:")
        lines.extend(_render_prop(k, v) for k, v in node.properties.items())
        lines.append(":END:")
    lines.extend(node.body)
    return "\n".join(lines)


def _merge_one_sided(nid: str, bn: OrgNode, surviving: OrgNode, deleted_side: str, conflicts: list[MergeConflict]) -> list[str]:
    if surviving == bn:
        return []
    conflicts.append(
        MergeConflict(
            node_id=nid,
            field="node",
            base=_render_node(bn),
            ours="" if deleted_side == "ours" else _render_node(surviving),
            theirs="" if deleted_side == "theirs" else _render_node(surviving),
        )
    )
    return [_render_node(surviving)]


def _merge_added(nid: str, on: OrgNode | None, tn: OrgNode | None, conflicts: list[MergeConflict]) -> list[str]:
    if on is not None and tn is not None and on != tn:
        conflicts.append(MergeConflict(node_id=nid, field="node", base="", ours=_render_node(on), theirs=_render_node(tn)))
        return [_render_node(on)]
    chosen = on if on is not None else tn
    return [_render_node(chosen)] if chosen is not None else []


def _merge_single_node(nid: str, bn: OrgNode | None, on: OrgNode | None, tn: OrgNode | None, conflicts: list[MergeConflict]) -> list[str]:
    if on is None and tn is None:
        return []
    if bn is None:
        return _merge_added(nid, on, tn, conflicts)
    if on is None:
        return _merge_one_sided(nid, bn, tn, "ours", conflicts)  # type: ignore[arg-type]
    if tn is None:
        return _merge_one_sided(nid, bn, on, "theirs", conflicts)
    stars = _merge_scalar(nid, "stars", bn.stars, on.stars, tn.stars, conflicts)
    heading = _merge_heading(nid, bn.heading, on.heading, tn.heading, conflicts)
    planning = _merge_planning(nid, bn.planning, on.planning, tn.planning, conflicts)
    props = _merge_props(nid, bn.properties, on.properties, tn.properties, conflicts)
    body = _merge_body(nid, bn.body, on.body, tn.body, conflicts)
    return [_render_node(OrgNode(nid, stars, heading, props, body, planning))]


def _parent_map(nodes: dict[str, OrgNode]) -> dict[str, str | None]:
    """Compute enclosing parent ID for each node from heading star nesting."""
    parents: dict[str, str | None] = {}
    stack: list[tuple[int, str]] = []
    for nid, node in nodes.items():
        level = len(node.stars)
        while stack and stack[-1][0] >= level:
            stack.pop()
        parents[nid] = stack[-1][1] if stack else None
        stack.append((level, nid))
    return parents


def _resolve_parent(
    nid: str, bp: str | None, op: str | None, tp: str | None, conflicts: list[MergeConflict]
) -> tuple[bool, str | None]:
    if op == tp:
        return op != bp, op
    if tp == bp:
        return True, op
    if op == bp:
        return True, tp
    conflicts.append(MergeConflict(nid, "parent", bp or "", op or "", tp or ""))
    return True, op


def _has_parent_cycle(nid: str, parents: dict[str, str | None]) -> bool:
    seen: set[str] = set()
    cur: str | None = nid
    while cur is not None:
        if cur in seen:
            return True
        seen.add(cur)
        cur = parents.get(cur)
    return False


def _nearest_surviving(pid: str | None, fallback: dict[str, str | None], surviving: set[str]) -> str | None:
    seen: set[str] = set()
    cur = pid
    while cur is not None and cur not in surviving:
        if cur in seen:
            return None
        seen.add(cur)
        cur = fallback.get(cur)
    return cur


def _resolve_node_parent(
    nid: str,
    common: set[str],
    b_par: dict[str, str | None],
    o_par: dict[str, str | None],
    t_par: dict[str, str | None],
    surviving: set[str],
    conflicts: list[MergeConflict],
) -> tuple[str | None, bool]:
    if nid not in common:
        raw_p = o_par.get(nid, t_par.get(nid))
        return (raw_p if raw_p in surviving else None), False
    moved, target = _resolve_parent(nid, b_par[nid], o_par[nid], t_par[nid], conflicts)
    if not moved:
        return _nearest_surviving(b_par[nid], b_par, surviving), False
    if target is not None and target not in surviving:
        conflicts.append(MergeConflict(nid, "parent", b_par[nid] or "", o_par[nid] or "", t_par[nid] or ""))
        return _nearest_surviving(b_par[nid], b_par, surviving), False
    return target, True


def _resolve_forest(
    order: list[str],
    b_par: dict[str, str | None],
    o_par: dict[str, str | None],
    t_par: dict[str, str | None],
    conflicts: list[MergeConflict],
) -> tuple[dict[str, str | None], set[str]]:
    surviving = set(order)
    common = set(b_par) & set(o_par) & set(t_par)
    desired: dict[str, str | None] = {}
    moves: list[str] = []
    for nid in order:
        parent, moved = _resolve_node_parent(nid, common, b_par, o_par, t_par, surviving, conflicts)
        desired[nid] = parent
        if moved:
            moves.append(nid)
    moved_ids: set[str] = set()
    for nid in moves:
        if _has_parent_cycle(nid, desired):
            conflicts.append(MergeConflict(nid, "parent", b_par[nid] or "", o_par[nid] or "", t_par[nid] or ""))
            desired[nid] = _nearest_surviving(b_par[nid], b_par, surviving)
        else:
            moved_ids.add(nid)
    return desired, moved_ids


def _build_children_map(
    order: list[str],
    desired: dict[str, str | None],
    moved_ids: set[str],
    stars_of: dict[str, int],
) -> dict[str | None, list[str]]:
    """Group surviving nodes under their resolved parent, preserving sibling order."""
    children: dict[str | None, list[str]] = {None: []}
    for nid in order:
        children[nid] = []
    for nid in order:
        if nid not in moved_ids:
            children[desired.get(nid)].append(nid)
    for nid in order:
        if nid in moved_ids:
            children[desired.get(nid)].append(nid)
    # Deeper-starred siblings must precede shallower ones so Org parsing never
    # nests a higher-star sibling under an earlier lower-star sibling.
    for sibs in children.values():
        if len(sibs) > 1:
            sibs.sort(key=lambda nid: -stars_of.get(nid, 1))
    return children


def _reconstruct_order(
    order: list[str],
    desired: dict[str, str | None],
    moved_ids: set[str],
    stars_of: dict[str, int],
) -> list[str]:
    """Preorder DFS over the resolved parent forest, preserving sibling order."""
    children = _build_children_map(order, desired, moved_ids, stars_of)
    out: list[str] = []
    visited: set[str] = set()

    def _visit(parent: str | None) -> None:
        for child in children[parent]:
            if child not in visited:
                visited.add(child)
                out.append(child)
                _visit(child)

    _visit(None)
    for nid in order:
        if nid not in visited:
            visited.add(nid)
            out.append(nid)
    return out


def _side_depth_delta(
    nid: str,
    parent: str,
    par: dict[str, str | None],
    nodes: dict[str, OrgNode],
) -> int | None:
    if par.get(nid) != parent or nid not in nodes or parent not in nodes:
        return None
    return max(1, len(nodes[nid].stars) - len(nodes[parent].stars))


def _resolve_depth_delta(
    nid: str,
    parent: str,
    b_par: dict[str, str | None],
    o_par: dict[str, str | None],
    t_par: dict[str, str | None],
    b_map: dict[str, OrgNode],
    o_map: dict[str, OrgNode],
    t_map: dict[str, OrgNode],
) -> int:
    b_d = _side_depth_delta(nid, parent, b_par, b_map)
    o_d = _side_depth_delta(nid, parent, o_par, o_map)
    t_d = _side_depth_delta(nid, parent, t_par, t_map)
    if o_d is not None and t_d is not None:
        return t_d if (o_d != t_d and b_d is not None and o_d == b_d) else o_d
    for val in (o_d, t_d, b_d):
        if val is not None:
            return val
    return 1


def _resolve_star_levels(
    order: list[str],
    desired: dict[str, str | None],
    stars_of: dict[str, int],
    b_par: dict[str, str | None],
    o_par: dict[str, str | None],
    t_par: dict[str, str | None],
    b_map: dict[str, OrgNode],
    o_map: dict[str, OrgNode],
    t_map: dict[str, OrgNode],
) -> dict[str, int]:
    """Derive heading star levels from the resolved parent forest so Org re-parses the exact tree."""
    resolved: dict[str, int] = {}
    visiting: set[str] = set()

    def _level(nid: str) -> int:
        if nid in resolved:
            return resolved[nid]
        parent = desired.get(nid)
        if parent is None or parent not in desired or parent in visiting:
            resolved[nid] = stars_of.get(nid, 1)
            return resolved[nid]
        visiting.add(nid)
        delta = _resolve_depth_delta(nid, parent, b_par, o_par, t_par, b_map, o_map, t_map)
        resolved[nid] = _level(parent) + delta
        visiting.discard(nid)
        return resolved[nid]

    for nid in order:
        _level(nid)
    return resolved


def _relevel_block(block: str, stars: int) -> str:
    """Rewrite a plain Org heading's leading stars to match its resolved tree depth."""
    lines = block.splitlines()
    if not lines:
        return block
    m = _HEADING_RE.match(lines[0])
    if not m or len(m.group(1)) == stars:
        return block
    lines[0] = ("*" * stars) + lines[0][len(m.group(1)) :]
    return "\n".join(lines)


def _apply_parent_moves(
    order: list[str],
    b_map: dict[str, OrgNode],
    o_map: dict[str, OrgNode],
    t_map: dict[str, OrgNode],
    stars_of: dict[str, int],
    merged_blocks: dict[str, list[str]],
    conflicts: list[MergeConflict],
) -> None:
    """Reconstruct linear Org order and heading depths from the resolved 3-way parent forest."""
    b_par, o_par, t_par = _parent_map(b_map), _parent_map(o_map), _parent_map(t_map)
    desired, moved_ids = _resolve_forest(order, b_par, o_par, t_par, conflicts)
    stars_of.update(_resolve_star_levels(order, desired, stars_of, b_par, o_par, t_par, b_map, o_map, t_map))
    order[:] = _reconstruct_order(order, desired, moved_ids, stars_of)
    for nid in order:
        merged_blocks[nid][0] = _relevel_block(merged_blocks[nid][0], stars_of[nid])


def _merge_order(base_ids: list[str], ours_ids: list[str], theirs_ids: list[str]) -> list[str]:
    """Preserve base order and insert newly added nodes right after their predecessor."""
    order = list(base_ids)
    present = set(order)
    for side in (ours_ids, theirs_ids):
        last_anchor: str | None = None
        for nid in side:
            if nid in present:
                last_anchor = nid
                continue
            pos = (order.index(last_anchor) + 1) if last_anchor in present else 0
            order.insert(pos, nid)
            present.add(nid)
            last_anchor = nid
    return order


def merge_org_trees(base: str, ours: str, theirs: str) -> tuple[str, list[MergeConflict]]:
    """3-way AST merge of Org documents keyed by `:ID:`, preserving file preamble."""
    b_pre, _ = _split_preamble(base)
    o_pre, _ = _split_preamble(ours)
    t_pre, _ = _split_preamble(theirs)
    b_map, o_map, t_map = parse_org_nodes(base), parse_org_nodes(ours), parse_org_nodes(theirs)
    all_ids = _merge_order(list(b_map), list(o_map), list(t_map))
    conflicts: list[MergeConflict] = []
    preamble = _merge_scalar("__preamble__", "preamble", b_pre, o_pre, t_pre, conflicts)
    merged_blocks: dict[str, list[str]] = {}
    stars_of: dict[str, int] = {}
    for nid in all_ids:
        blocks = _merge_single_node(nid, b_map.get(nid), o_map.get(nid), t_map.get(nid), conflicts)
        if blocks:
            merged_blocks[nid] = blocks
            first = blocks[0].splitlines()[0]
            m = _HEADING_RE.match(first)
            stars_of[nid] = len(m.group(1)) if m else 1
    surviving = [nid for nid in all_ids if nid in merged_blocks]
    _apply_parent_moves(surviving, b_map, o_map, t_map, stars_of, merged_blocks, conflicts)
    rendered = [block for nid in surviving for block in merged_blocks[nid]]
    parts = ([preamble] if preamble else []) + rendered
    return ("\n".join(parts) + ("\n" if parts else "")), conflicts
