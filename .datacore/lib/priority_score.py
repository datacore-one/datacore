#!/usr/bin/env python3
"""The intent graph: why work matters, and what is missing.

What changed and why
--------------------
This module used to hold four bespoke readers over four schemas — `rank` in
one, `stage`+`autonomy` in another, `horizon`+`status` in a third, and a
markdown table parsed by regex in the fourth — plus a hardcoded band order
(1000 > 500 > 200 > 100) asserting that personal goals always outrank venture
goals. That was an invented ladder standing in for one the system already
specifies.

`2-datacore/1-tracks/ops/Intent-Graph.md` — adapted from the Swarm Foundation
Mission.md structure — has held the real graph since 2026-02-21: Vision ->
Intents (5) -> Goals (19, every one with a success criterion) -> Initiatives
(64) -> Projects. `modules/gtd/skills/intent-routing.md` kept only the five
level-1 rows as a keyword table, and that lossy projection is what every
scorer read. Four levels of measurable structure sat unused by any code.

So there are no bespoke readers now. `.datacore/intents.org` is generated from
the markdown by intent_graph_convert.py and parsed by org-workspace, which
already understands nesting, properties and tags. Heading depth carries
what-serves-what; `:SERVES:` carries the cross-branch edges that make it a DAG.

Ranking follows the graph's OWN stated rules rather than invented weights:

  * "multi-intent projects get worked on first" (source doc, Priority rule)
  * the weekly spotlight in 0-personal/org/priorities.yaml raises one branch
    without rewriting the graph — priorities change while goals stay put

And because the structure is explicit, absence is computable. gaps() answers
the Review Protocol questions the source doc already asks: which intents got
no work, which leaves have no tasks, which success criteria cannot be
measured, which high-leverage nodes are being ignored.

    from priority_score import IntentGraph
    g = IntentGraph.load(root)
    g.score_10("publish the GEO batch", container="5-plur")
    g.gaps()
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from intent_sources import IntentInputError, mapping, org_nodes, spaces  # noqa: E402

#: Work matching nothing on the graph. `task_queue.calculate_priority` treats
#: 5 as neutral, so unmapped work keeps exactly today's behaviour — absence of
#: alignment is not evidence of unimportance, it is evidence of a missing edge.
NEUTRAL = 5.0
ON_GRAPH = 6.0
HIGH_LEVERAGE = 8.0        # the source doc's own priority rule
SPOTLIT = 10.0             # named in this week's spotlight

INTENTS_ORG = ".datacore/intents.org"
#: Node kinds, most specific first: a transitional `:initiative:project:` is a project.
NODE_KINDS = ("project", "duty", "cadence", "operations", "constraint", "vision", "intent",
              "goal", "initiative")
#: What a leaf may be: work with an end, work that recurs, or a rule the work must keep.
LEAF_KINDS = {"project", "duty", "cadence", "operations", "constraint"}
#: The owner's stated priorities. In the private personal space so the git sync
#: carries every edit to every machine; one path, no fallback (2026-12-15).
SPOTLIGHT_YAML = "0-personal/org/priorities.yaml"


@dataclass
class Node:
    id: str
    title: str
    level: int
    success: str = ""
    serves: tuple[str, ...] = ()      # extra parents (cross-branch)
    parent: str | None = None         # tree parent, from heading nesting
    children: list[str] = field(default_factory=list)
    keywords: tuple[str, ...] = ()
    #: Lane switch (delegation gate, reworked 2026-08-28 per the owner): a
    #: node with :SWITCH: off makes work matching its :KEYWORDS: ineligible
    #: for autonomous execution. No banned-word lists — a lane is on or off.
    switch: str = ""
    #: Explicit :KEYWORDS: for lane matching. Deliberately separate from the
    #: title-derived `keywords` used for scoring: an ineligibility decision
    #: must never ride on words like "research" scraped from a title.
    lane_keywords: tuple[str, ...] = ()
    #: Extra properties surfaced in review outlines. Kept as plain fields
    #: rather than a dict so a typo fails loudly at construction.
    gate: str = ""
    target: str = ""
    metric: str = ""
    owner: str = ""
    benchmark: str = ""
    window: str = ""
    banned: str = ""
    why: str = ""
    status: str = ""
    note: str = ""
    source: str = ""
    #: The project model (owner, 2026-11-05). `kind` comes from the heading's own
    #: tags. :ROADMAP: names the roadmap item, which owns that project's check.
    kind: str = ""
    canvas: str = ""
    done_when: str = ""
    roadmap: str = ""


def _keywords(title: str) -> tuple[str, ...]:
    """Distinctive words from a node title, for matching work against it.

    Stopwords stripped and short tokens dropped, because a graph node called
    "Costs stay minimal" must not match every task mentioning "stay"."""
    stop = {"the", "a", "an", "is", "are", "as", "of", "for", "to", "and", "in",
            "on", "with", "without", "that", "by", "it", "its", "into", "from",
            "be", "can", "will", "has", "have", "not", "no", "at", "or", "but",
            "this", "their", "them", "they", "we", "our", "you", "your", "all",
            "more", "most", "own", "via", "per", "up", "out", "first", "new",
            "work", "works", "make", "makes", "use", "uses", "using", "get",
            "gets", "stay", "stays", "enough", "good", "great", "well"}
    return tuple(w for w in re.findall(r"[a-z0-9]{4,}", title.lower())
                 if w not in stop)


class IntentGraph:
    # Consumers must refuse legacy loaders that turn invalid sources into emptiness.
    INPUT_CONTRACT_VERSION = 1

    def __init__(self, nodes: dict[str, Node], spotlight: list[dict],
                 tag_map: dict[str, str], *, space_tags=None, space_paths=None):
        self.nodes = nodes
        self.spotlight = spotlight
        self.tag_map = tag_map
        self.space_tags = space_tags or {}
        self.space_paths = space_paths or {}

    # ── loading ──────────────────────────────────────────────────────────

    @classmethod
    def load(cls, root: Path) -> "IntentGraph":
        """Every space's graph, composed.

        The personal view IS the union: the principal works across ventures, so
        seeing them together is the point rather than a reporting extra. One
        graph could only ever describe one venture, which is why 154 tasks in
        six other spaces had no branch to hang from.

        Space ids are namespaced (`example:north-star`) so two ventures may both
        have a "growth" node, while `:SERVES:` can still cross spaces when one
        venture's work genuinely serves another's goal.
        """
        root = Path(root).resolve(strict=True)
        entries = spaces(root)
        nodes = cls._read_org(root / INTENTS_ORG, root=root)
        for entry in entries:
            nodes.update(cls._read_org(root / entry['path'] / 'org/intents.org',
                                       prefix=entry['name'], root=root))
        paths = {entry['name']: entry['path'] for entry in entries}
        tags = cls._read_tag_map(root)
        scoped = {entry['name']: cls._read_tag_map(root, entry['path']) for entry in entries
                  if entry['path'] != '.'}
        graph = cls(nodes, cls._read_spotlight(root / SPOTLIGHT_YAML, root=root),
                    tags, space_tags=scoped, space_paths=paths)
        graph._resolve_serves()
        graph._validate_dag()
        for item in graph.spotlight:
            item['id'] = graph.resolve_id(item['id'])
        return graph

    def canonical_space(self, value: str) -> str:
        if not value:
            return ''
        candidates = {name for name, path in self.space_paths.items()
                      if value in (name, path, Path(path).name)}
        # Old ordinal-qualified references remain readable after a renumbering.
        # Only an existing stable identity can supply the suffix's meaning.
        legacy = re.fullmatch(r'[0-9]+-(.+)', value)
        if legacy and legacy[1] in self.space_paths:
            candidates.add(legacy[1])
        if len(candidates) > 1:
            raise IntentInputError('ambiguous legacy space reference')
        return next(iter(candidates), value)

    def resolve_id(self, target: str, space: str = '') -> str:
        if ':' in target:
            prefix, identity = target.split(':', 1)
            if prefix == '@root':
                return identity
            return f'{self.canonical_space(prefix)}:{identity}'
        space = self.canonical_space(space)
        local = f'{space}:{target}'
        if space and local in self.nodes:
            return local
        return target

    def _resolve_serves(self) -> None:
        """Rewrite `:SERVES:` targets to fully-qualified ids.

        A bare id resolves within its own space first, then globally — so a
        space's file stays readable without repeating its own prefix, and a
        deliberate cross-space link (`5-plur:knowledge-exchange`) still works.
        """
        for nid, n in list(self.nodes.items()):
            space = nid.split(":", 1)[0] if ":" in nid else ""
            # Missing targets remain visible to gaps(); never guess another id.
            self.nodes[nid] = replace(n, serves=tuple(self.resolve_id(t, space) for t in n.serves))

    def _validate_dag(self):
        # Kahn's algorithm avoids recursion limits on valid deep graphs.
        pending = {nid: set(self.parents(nid)) for nid in self.nodes}
        children = {nid: [] for nid in self.nodes}
        for nid, parents in pending.items():
            for parent in parents:
                children[parent].append(nid)
        ready = [nid for nid, parents in pending.items() if not parents]
        count = 0
        while ready:
            parent = ready.pop()
            count += 1
            for child in children[parent]:
                pending[child].remove(parent)
                if not pending[child]:
                    ready.append(child)
        if count != len(self.nodes):
            raise IntentInputError('intent graph contains a cycle; preserve and repair the source')

    @staticmethod
    def _read_org(f: Path, prefix: str = "", *, root=None) -> dict[str, Node]:
        """Use the declared Org parser on a bounded read-only snapshot."""
        nodes: dict[str, Node] = {}
        stack: list[tuple[int, str]] = []   # (heading depth, id)
        for n in org_nodes(root or f.parent, f):
            depth = n.level
            while stack and stack[-1][0] >= depth:
                stack.pop()
            nid = n.get_property("INTENT_ID")
            if not nid:
                continue
            if not isinstance(nid, str) or re.search(r'[:\s]', nid):
                raise IntentInputError('intent id must be an unqualified nonempty token')
            # Namespace by space so two ventures may share a node name.
            nid = f"{prefix}:{nid}" if prefix else nid
            if nid in nodes:
                raise IntentInputError('duplicate intent id; preserve and reconcile the source')
            parent = stack[-1][1] if stack else None
            title = (n.heading or "").strip()
            serves = tuple((n.get_property("SERVES") or "").split())
            lane_kw = tuple((n.get_property("KEYWORDS") or "").lower().split())
            if (n.get_property('SWITCH') or '').strip().lower() not in ('', 'on', 'off'):
                raise IntentInputError('invalid intent lane switch')
            level = n.get_property('LEVEL') or '0'
            if not re.fullmatch(r'[0-9]+', level):
                raise IntentInputError('invalid intent level')
            nodes[nid] = Node(id=nid, title=title,
                              level=int(level),
                              success=(n.get_property("SUCCESS") or "").strip(),
                              serves=serves, parent=parent,
                              keywords=_keywords(title),
                              lane_keywords=lane_kw,
                              kind=next((k for k in NODE_KINDS if k in n.shallow_tags), ""),
                              **{k: (n.get_property(k.upper()) or "").strip()
                                 for k in ("switch", "gate", "target", "metric",
                                           "owner", "benchmark", "window",
                                           "banned", "why", "status", "note",
                                           "source", "canvas", "done_when",
                                           "roadmap")})
            if parent and parent in nodes:
                nodes[parent].children.append(nid)
            stack.append((depth, nid))
        return nodes

    @staticmethod
    def _read_spotlight(f: Path, *, root=None) -> list[dict]:
        """This week's spotlight. Deliberately NOT part of the graph: the graph
        is where you're heading, the spotlight is what you're doing about it
        now. Re-ranking on Monday must not look like a change of direction."""
        data = mapping(root or f.parent, f)
        values = data.get('spotlight', data.get('priorities', []))
        if not isinstance(values, list):
            raise IntentInputError('spotlight must be a list')
        out = []
        for i, p in enumerate(values, 1):
            if isinstance(p, str):
                out.append({"id": p, "rank": i, "keywords": ()})
            elif isinstance(p, dict):
                rank = p.get('rank', i)
                if isinstance(rank, str) and rank.isascii() and rank.isdigit():
                    rank = int(rank)
                keywords = p.get('keywords', [])
                if (type(rank) is not int or rank < 1 or not isinstance(keywords, list)
                        or any(not isinstance(k, str) or not k for k in keywords)
                        or any(key in p and not isinstance(p[key], str)
                               for key in ('id', 'intent', 'statement', 'priority'))):
                    raise IntentInputError('invalid spotlight entry')
                out.append({
                    "id": p.get("id") or p.get("intent") or "",
                    "rank": rank,
                    "statement": str(p.get("statement") or p.get("priority") or ""),
                    "keywords": tuple(k.lower() for k in keywords),
                })
            else:
                raise IntentInputError('invalid spotlight entry')
        return out

    @staticmethod
    def _read_tag_map(root: Path, relative: str = '.') -> dict[str, str]:
        """Focus-area tag -> intent id, read from the DIP-0014 tag registries.

        NOT a new registry. DIP-0014 already declares tags "a coding language"
        whose purpose is cross-system integration and "planning and
        prioritization across contexts" — linking a tag to the intent it serves
        is exactly that, so it is an `intent:` field on existing entries rather
        than a parallel file that would drift from them.

        Read one registry at a time. System bindings have priority; a local
        tag's interpretation is available only to tasks from that same space.
        """
        out: dict[str, str] = {}
        data = mapping(root, root / relative / '.datacore/tags.yaml')
        def entry(tag, spec):
            if not isinstance(spec, dict) or 'intent' not in spec:
                return
            identity = spec['intent']
            if not isinstance(identity, str) or not identity or re.search(r'\s', identity):
                raise IntentInputError('invalid tag intent binding')
            alias = spec.get('org', '')
            if not isinstance(alias, str):
                raise IntentInputError('invalid tag alias')
            for key in (tag, alias.strip(':')):
                if not key:
                    continue
                if not isinstance(key, str):
                    raise IntentInputError('invalid tag identity')
                key = key.lower()
                if key in out and out[key] != identity:
                    raise IntentInputError('ambiguous tag intent binding')
                out[key] = identity
        # Current keyed sections and DIP-0014's tags/category/list format.
        for name, section in data.items():
            if name == 'tags':
                if not isinstance(section, dict):
                    raise IntentInputError('invalid tag registry')
                for category in section.values():
                    if isinstance(category, list):
                        for spec in category:
                            if not isinstance(spec, dict) or not isinstance(spec.get('id'), str):
                                raise IntentInputError('invalid tag registry entry')
                            entry(spec['id'], spec)
                    elif isinstance(category, dict):
                        for tag, spec in category.items():
                            entry(tag, spec)
                    else:
                        raise IntentInputError('invalid tag category')
            elif isinstance(section, dict):
                for tag, spec in section.items():
                    entry(tag, spec)
        return out

    def tag_intent(self, tag: str, space: str = '') -> str | None:
        tag = str(tag).lower()
        if tag in self.tag_map:
            return self.resolve_id(self.tag_map[tag])
        space = self.canonical_space(space)
        target = self.space_tags.get(space, {}).get(tag)
        return self.resolve_id(target, space) if target is not None else None

    # ── graph ────────────────────────────────────────────────────────────

    def parents(self, nid: str) -> list[str]:
        """Tree parent plus cross-branch :SERVES: targets."""
        n = self.nodes.get(nid)
        if not n:
            return []
        return [p for p in ([n.parent] if n.parent else []) + list(n.serves)
                if p in self.nodes]

    def ancestors(self, nid: str) -> set[str]:
        seen, stack = set(), [nid]
        while stack:
            cur = stack.pop()
            for p in self.parents(cur):
                if p not in seen:
                    seen.add(p)
                    stack.append(p)
        return seen

    def is_high_leverage(self, nid: str) -> bool:
        """Serves more than one intent — the source doc's definition, and its
        stated reason to work on something first."""
        return len({identity for identity in {nid} | self.ancestors(nid)
                    if identity in self.nodes and self.nodes[identity].level == 1}) > 1

    def leaves(self) -> list[Node]:
        """Structural leaves — nodes with no children declared beneath them."""
        return [n for n in self.nodes.values() if not n.children]

    def frontier(self, done: set[str] | None = None) -> list[Node]:
        """Where work actually happens right now.

        A node is not permanently an "initiative" or a "project" — its kind is
        emergent. While anything beneath it is open it is an aggregator; once
        everything beneath it is done it becomes the actionable thing itself
        and advances to the frontier. So the frontier MOVES UPWARD as work
        completes, and `:LEVEL:` only records which depth a node was authored
        at, never what it currently is.

        This is the same rule org-mode already applies to a heading with TODO
        children, which is why the intent graph and next_actions.org are the
        same shape at different granularities.
        """
        done = done or set()
        out = []
        for n in self.nodes.values():
            live = [c for c in n.children if c not in done]
            if not live and n.id not in done:
                out.append(n)
        return out

    # ── matching and scoring ─────────────────────────────────────────────

    @staticmethod
    def _hits(hay: str, kws) -> int:
        """Token-boundary, never substring: `plur` must not fire on "plural"."""
        return sum(1 for k in kws
                   if re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", hay))

    def match(self, text: str, container: str = "", tags=()) -> Node | None:
        """Which graph node is this work serving?

        Tag mapping wins over keyword guessing — a task tagged `:plur:` is
        placed by declaration, not inference. Keywords are the fallback for
        work that carries no mapped tag.
        """
        for t in tags or ():
            nid = self.tag_intent(t, container)
            if nid is not None:
                # A broken declaration stays unplaced; guessing would conceal it.
                return self.nodes.get(nid)
        # Container is deliberately NOT part of the haystack. Blending it in
        # let a space directory named after a node ("9-nightshift") match that
        # node for every item inside it, scoring the whole space identically —
        # the same saturation bug in a new place. Scoping now comes from the
        # tag registry, so the container is context, never evidence.
        hay = (text or "").lower()
        container = self.canonical_space(container)
        best, best_key, ambiguous = None, (0, 0, 0), False
        for n in self.nodes.values():
            owner = n.id.split(':', 1)[0] if ':' in n.id else ''
            if container and owner and owner != container:
                continue
            if not n.keywords:
                continue
            h = self._hits(hay, n.keywords)
            # Content matches first, then local ownership, then specificity.
            key = (h, int(bool(container) and owner == container), n.level)
            if h and key > best_key:
                best, best_key, ambiguous = n, key, False
            elif h and key == best_key:
                ambiguous = True
        return None if ambiguous else best

    def spotlight_rank(self, nid: str | None) -> int | None:
        """Is this node, or anything it serves, named in this week's spotlight?"""
        if not nid:
            return None
        family = {nid} | self.ancestors(nid)
        best = None
        for s in self.spotlight:
            if s.get("id") and s["id"] in family:
                best = s['rank'] if best is None else min(best, s['rank'])
        return best

    def hard_gate(self, text: str, tags=()) -> str | None:
        """Park reason when this work belongs to a lane that is switched OFF.

        Delegation-gate epic (datacore#59/#62), reworked 2026-08-28 per the
        owner: no banned-word lists — a lane (a bot, a research track, a
        product line) is an intent node with `:SWITCH: on|off`, and flipping
        one property is the whole control surface. Work matching an OFF
        node's `:KEYWORDS:` is ineligible for autonomous execution until the
        switch flips back. First lane: Meridian HMM research OFF while the
        HL bot lane is ON — a full HMM cluster executed across multiple
        nights because no graph encoded that standing priority.

        Matching uses ONLY explicit `:KEYWORDS:` — never title-derived words
        (an OFF lane titled "HMM research" must not gate every task
        containing "research"). An OFF node without `:KEYWORDS:` gates
        nothing. Tokens split on every non-alphanumeric so `hmm_strategy`
        yields `hmm`; hyphen/underscore keywords match as substrings under
        either separator. `:APPROVED_BY:` on a task is the human override;
        callers enforce that, not this method.
        """
        match = self.blocked_lane(text, tags)
        if match is None:
            return None
        node, kw = match
        why = f" — {node.why}" if node.why else ""
        return f"lane OFF: '{node.title}' [{node.id}] matched '{kw}'{why}"

    def blocked_lane(self, text: str, tags=()):
        """Structured lane identity; persisted wake decisions must not parse prose."""
        low = f"{text} {' '.join(tags)}".lower()
        tokens = set(re.findall(r"[a-z0-9]+", low))
        for node in self.nodes.values():
            if node.switch.strip().lower() != "off" or not node.lane_keywords:
                continue
            for kw in node.lane_keywords:
                if "_" in kw or "-" in kw:
                    hit = any(v in low for v in
                              {kw, kw.replace("-", "_"), kw.replace("_", "-")})
                else:
                    hit = kw in tokens
                if hit:
                    return node, kw
        return None

    def score_10(self, text: str, container: str = "", tags=()) -> float:
        """0-10 for `task_queue.calculate_priority`, which treats 5 as neutral.

        Follows the graph's own rules: spotlight first, then the doc's
        multi-intent priority rule, then merely being on the graph at all.
        """
        node = self.match(text, container, tags)
        if node is None:
            # Unmapped is neutral, never penalised — it means a missing edge,
            # which gaps() reports rather than this silently downranking.
            #
            # Spotlight keywords are matched against CONTENT ONLY. Including
            # the container would let the keyword "plur" match the directory
            # "5-plur" and score every item in that space at 10.0 — the same
            # saturation that made all 209 tasks in a space rank identically.
            for s in self.spotlight:
                if s.get("keywords") and self._hits(text.lower(), s["keywords"]):
                    return max(ON_GRAPH, SPOTLIT - (s["rank"] - 1) * 0.5)
            return NEUTRAL
        rank = self.spotlight_rank(node.id)
        if rank is not None:
            return max(ON_GRAPH, SPOTLIT - (rank - 1) * 0.5)
        if self.is_high_leverage(node.id) or any(
                self.is_high_leverage(a) for a in self.ancestors(node.id)):
            return HIGH_LEVERAGE
        return ON_GRAPH

    # ── gaps ─────────────────────────────────────────────────────────────

    def gaps(self, task_index: dict[str, int] | None = None) -> list[dict]:
        """What is missing. This is the point of having a structure at all.

        Implements the Review Protocol the source doc already prescribes —
        "which intents got zero work?", "any stale nodes?" — plus the checks
        that only became possible once leaves could be compared against real
        tasks. Each gap is a named hole, which is proposable work: it turns
        agents from producers of more output into fillers of specific
        absences.

        `task_index` maps intent id -> number of open tasks. Omit it and the
        work-coverage checks are skipped rather than guessed at.
        """
        out: list[dict] = []
        for n in self.nodes.values():
            if n.level == 2 and not n.success:
                out.append({"kind": "unmeasurable", "id": n.id,
                            "detail": "goal has no success criterion — aspiration, not a goal"})
            if n.success and re.search(r"not yet instrumented|TBD|\?\?", n.success, re.I):
                out.append({"kind": "uninstrumented", "id": n.id,
                            "detail": f"success criterion cannot be measured: {n.success[:60]}"})
            for s in n.serves:
                if s not in self.nodes:
                    out.append({"kind": "broken_link", "id": n.id,
                                "detail": f"serves '{s}', which is not in the graph"})
        for s in self.spotlight:
            # An entry with no resolvable id is the same failure as one naming
            # a missing node: this week's stated priority cannot be connected
            # to any stated goal. Skipping the id-less case would hide exactly
            # the priorities that most need the link.
            sid = s.get("id")
            if sid and sid in self.nodes:
                continue
            label = sid or (s.get("statement") or "?")[:44]
            out.append({"kind": "spotlight_off_graph", "id": label,
                        "detail": "this week's priority serves no node in the graph"})
        if task_index is not None:
            # The frontier is where work either exists or is missing. Nodes
            # deeper in the tree are covered by their descendants; nodes above
            # the frontier are aggregates and are not supposed to carry tasks
            # of their own. Checking every node instead of the frontier is what
            # would turn one real gap into a hundred noisy ones.
            done = {nid for nid in self.nodes if task_index.get(nid, 0) == 0
                    and self._descendants(nid) and all(
                        task_index.get(d, 0) == 0 for d in self._descendants(nid))}
            for n in self.frontier():
                if not task_index.get(n.id, 0):
                    out.append({"kind": "frontier_no_work", "id": n.id,
                                "detail": "nothing open beneath it and no tasks — "
                                          "this is where the next action must be defined"})
            for n in self.nodes.values():
                covered = task_index.get(n.id, 0)
                if n.level == 1 and not covered:
                    out.append({"kind": "no_work", "id": n.id,
                                "detail": "intent has no open tasks anywhere beneath it"})
                if self.is_high_leverage(n.id) and not covered:
                    out.append({"kind": "ignored_high_leverage", "id": n.id,
                                "detail": "multi-intent node with no open tasks — "
                                          "the graph's own rule says work these first"})
        out += self._project_gaps()
        return out

    def _is_closed(self, nid: str) -> bool:
        return self.nodes[nid].status.lower().startswith(("done", "cancel", "deferred"))

    def _project_gaps(self) -> list[dict]:
        """The project model's checks, only in spaces that hold a project node.

        A space opts in by migrating. Reporting every leaf of an unmigrated graph
        would bury the gaps that matter in hundreds that nobody has decided to fix.
        """
        def space(n):
            return n.id.split(":", 1)[0] if ":" in n.id else ""

        adopted = {space(n) for n in self.nodes.values() if n.kind == "project"}
        out: list[dict] = []
        for n in self.nodes.values():
            if space(n) not in adopted or self._is_closed(n.id):
                continue
            if n.children and all(self._is_closed(c) for c in n.children if c in self.nodes):
                out.append({"kind": "children_closed", "id": n.id,
                            "detail": "all children are closed: check this node, and if it is "
                                      "not achieved, the gap is the next project"})
            if not n.children and n.kind not in LEAF_KINDS:
                out.append({"kind": "leaf_unclassified", "id": n.id,
                            "detail": "a leaf must be a project, a duty or a constraint"})
            if n.kind == "project":
                if not n.canvas or n.canvas.lower() == "none yet":
                    out.append({"kind": "project_no_canvas", "id": n.id,
                                "detail": "every project has a canvas"})
                if not n.done_when and not n.roadmap:
                    out.append({"kind": "project_no_done_when", "id": n.id,
                                "detail": "nothing says when this project is finished"})
        return out

    def _descendants(self, nid: str) -> set[str]:
        seen, stack = set(), [nid]
        while stack:
            cur = stack.pop()
            for c in self.nodes.get(cur, Node("", "", 0)).children:
                if c not in seen:
                    seen.add(c)
                    stack.append(c)
        return seen


def _cli() -> int:
    ap = argparse.ArgumentParser(description="Intent graph: score work, find gaps.")
    ap.add_argument("text", nargs="*")
    ap.add_argument("--root", default=str(Path.home() / "Data"))
    ap.add_argument("--container", default="")
    ap.add_argument("--tags", default="")
    ap.add_argument("--graph", action="store_true")
    ap.add_argument("--gaps", action="store_true")
    a = ap.parse_args()
    root = Path(a.root).expanduser()
    g = IntentGraph.load(root)

    if a.graph:
        for n in sorted(g.nodes.values(), key=lambda n: (n.level, n.id)):
            flag = "HL" if g.is_high_leverage(n.id) else "  "
            print(f"  L{n.level} {flag} {n.id:38} {n.title[:52]}")
        print(f"\n  {len(g.nodes)} nodes, {len(g.leaves())} leaves, "
              f"{sum(1 for n in g.nodes if g.is_high_leverage(n))} high-leverage")
        return 0
    if a.gaps:
        from intent_tasks import task_index          # noqa: E402
        gaps = g.gaps(task_index(root, g))
        by_kind: dict[str, int] = {}
        for x in gaps:
            by_kind[x["kind"]] = by_kind.get(x["kind"], 0) + 1
        for x in gaps[:24]:
            print(f"  {x['kind']:22} {x['id'][:34]:36} {x['detail'][:52]}")
        print("\n  " + "  ".join(f"{k}={v}" for k, v in sorted(by_kind.items())))
        return 0

    tags = [t for t in a.tags.split(",") if t]
    node = g.match(" ".join(a.text), a.container, tags)
    print(json.dumps({
        "score": g.score_10(" ".join(a.text), a.container, tags),
        "matched": node.id if node else None,
        "title": node.title if node else None,
        "high_leverage": g.is_high_leverage(node.id) if node else False,
        "spotlight_rank": g.spotlight_rank(node.id if node else None),
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(_cli())
