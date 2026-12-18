"""Directed Acyclic Graph (DAG) with deterministic Kahn topological sort & cycle detection."""
from __future__ import annotations

import heapq
from typing import Iterable, Mapping


class CycleError(ValueError):
    """Raised when a dependency graph contains a cycle."""

    def __init__(self, remaining: list[str]) -> None:
        self.remaining = remaining
        super().__init__(f"dependency cycle involving: {', '.join(remaining)}")


def _build_graph(deps: Mapping[str, Iterable[str]]) -> tuple[dict[str, set[str]], dict[str, int]]:
    nodes: set[str] = set(deps.keys())
    for reqs in deps.values():
        nodes.update(reqs)
    dependents: dict[str, set[str]] = {n: set() for n in nodes}
    indegree: dict[str, int] = {n: 0 for n in nodes}
    for node, reqs in deps.items():
        for req in set(reqs):
            dependents[req].add(node)
            indegree[node] += 1
    return dependents, indegree


def topo_sort(deps: Mapping[str, Iterable[str]]) -> list[str]:
    """Return dependencies before dependents using Kahn's algorithm (lexicographic tie-break)."""
    dependents, indegree = _build_graph(deps)
    ready = [n for n, deg in indegree.items() if deg == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        cur = heapq.heappop(ready)
        order.append(cur)
        for nxt in dependents[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    if len(order) != len(indegree):
        stuck = sorted(n for n, deg in indegree.items() if deg > 0)
        raise CycleError(stuck)
    return order
