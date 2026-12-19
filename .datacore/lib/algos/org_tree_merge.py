"""AST-level 3-way Org-mode tree merge keyed by :ID: with conflict reporting."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_HEADING_RE = re.compile(r"^(\*+)\s+(.*)$")
_PROP_RE = re.compile(r"^:([A-Za-z0-9_-]+):\s*(.*)$")
_MISSING = "\x00__MISSING__"


@dataclass(frozen=True)
class OrgNode:
    node_id: str
    stars: str
    heading: str
    properties: dict[str, str] = field(default_factory=dict)
    body: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeConflict:
    node_id: str
    field: str
    base: str
    ours: str
    theirs: str


def _parse_single(lines: list[str], fallback_idx: int) -> OrgNode:
    m = _HEADING_RE.match(lines[0])
    stars, heading = (m.group(1), m.group(2)) if m else ("*", lines[0])
    props: dict[str, str] = {}
    body: list[str] = []
    in_props = False
    for line in lines[1:]:
        stripped = line.strip()
        if stripped == ":PROPERTIES:":
            in_props = True
        elif stripped == ":END:" and in_props:
            in_props = False
        elif in_props:
            pm = _PROP_RE.match(stripped)
            if pm:
                props[pm.group(1)] = pm.group(2)
        else:
            body.append(line)
    nid = props.get("ID") or f"__anon_{fallback_idx}"
    return OrgNode(node_id=nid, stars=stars, heading=heading, properties=props, body=tuple(body))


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
    nodes = [_parse_single(chunk, i) for i, chunk in enumerate(chunks)]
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


def _merge_props(nid: str, b: dict[str, str], o: dict[str, str], t: dict[str, str], conflicts: list[MergeConflict]) -> dict[str, str]:
    keys = list(dict.fromkeys([*b.keys(), *o.keys(), *t.keys()]))
    out: dict[str, str] = {}
    for k in keys:
        val = _merge_scalar(nid, f"prop:{k}", b.get(k, _MISSING), o.get(k, _MISSING), t.get(k, _MISSING), conflicts)
        if val != _MISSING:
            out[k] = val
    return out


def _merge_body(nid: str, b: tuple[str, ...], o: tuple[str, ...], t: tuple[str, ...], conflicts: list[MergeConflict]) -> tuple[str, ...]:
    if o == t or t == b:
        return o
    if o == b:
        return t
    conflicts.append(MergeConflict(node_id=nid, field="body", base="\n".join(b), ours="\n".join(o), theirs="\n".join(t)))
    return o


def _render_node(node: OrgNode) -> str:
    lines = [f"{node.stars} {node.heading}"]
    if node.properties:
        lines.append(":PROPERTIES:")
        lines.extend(f":{k}: {v}" for k, v in node.properties.items())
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
    heading = _merge_scalar(nid, "heading", bn.heading, on.heading, tn.heading, conflicts)
    props = _merge_props(nid, bn.properties, on.properties, tn.properties, conflicts)
    body = _merge_body(nid, bn.body, on.body, tn.body, conflicts)
    return [_render_node(OrgNode(nid, stars, heading, props, body))]


def merge_org_trees(base: str, ours: str, theirs: str) -> tuple[str, list[MergeConflict]]:
    """3-way AST merge of Org documents keyed by `:ID:`, preserving file preamble."""
    b_pre, _ = _split_preamble(base)
    o_pre, _ = _split_preamble(ours)
    t_pre, _ = _split_preamble(theirs)
    b_map, o_map, t_map = parse_org_nodes(base), parse_org_nodes(ours), parse_org_nodes(theirs)
    all_ids = list(dict.fromkeys([*b_map.keys(), *o_map.keys(), *t_map.keys()]))
    conflicts: list[MergeConflict] = []
    preamble = _merge_scalar("__preamble__", "preamble", b_pre, o_pre, t_pre, conflicts)
    rendered: list[str] = []
    for nid in all_ids:
        rendered.extend(_merge_single_node(nid, b_map.get(nid), o_map.get(nid), t_map.get(nid), conflicts))
    parts = ([preamble] if preamble else []) + rendered
    return ("\n".join(parts) + ("\n" if parts else "")), conflicts
