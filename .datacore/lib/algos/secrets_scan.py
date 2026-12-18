"""Aho-Corasick O(n + m + z) multi-pattern automaton and Shannon entropy token filter."""
from __future__ import annotations

import math
import re
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Iterable

_TOKEN_RE = re.compile(r"[A-Za-z0-9+/_\-]{8,}={0,2}")


@dataclass(frozen=True)
class PatternHit:
    start: int
    end: int
    pattern: str


@dataclass
class _Node:
    children: dict[str, int] = field(default_factory=dict)
    fail: int = 0
    outputs: list[str] = field(default_factory=list)


class AhoCorasick:
    """Single-pass multi-pattern matcher with BFS failure links."""

    def __init__(self, patterns: Iterable[str]) -> None:
        self._nodes: list[_Node] = [_Node()]
        for pat in dict.fromkeys(p for p in patterns if p):
            self._insert(pat)
        self._build_links()

    def _insert(self, pattern: str) -> None:
        state = 0
        for ch in pattern:
            nxt = self._nodes[state].children.get(ch)
            if nxt is None:
                nxt = len(self._nodes)
                self._nodes[state].children[ch] = nxt
                self._nodes.append(_Node())
            state = nxt
        self._nodes[state].outputs.append(pattern)

    def _build_links(self) -> None:
        q: deque[int] = deque()
        for child in self._nodes[0].children.values():
            q.append(child)
        while q:
            cur = q.popleft()
            for ch, nxt in self._nodes[cur].children.items():
                q.append(nxt)
                f = self._nodes[cur].fail
                while f and ch not in self._nodes[f].children:
                    f = self._nodes[f].fail
                self._nodes[nxt].fail = self._nodes[f].children.get(ch, 0)
                self._nodes[nxt].outputs.extend(self._nodes[self._nodes[nxt].fail].outputs)

    def search(self, text: str) -> list[PatternHit]:
        hits: list[PatternHit] = []
        state = 0
        for idx, ch in enumerate(text):
            while state and ch not in self._nodes[state].children:
                state = self._nodes[state].fail
            state = self._nodes[state].children.get(ch, 0)
            for pat in self._nodes[state].outputs:
                hits.append(PatternHit(start=idx - len(pat) + 1, end=idx + 1, pattern=pat))
        return hits

    def redact(self, text: str, replacement: str = "[REDACTED]") -> str:
        """Replace all matched spans (merging overlapping intervals) in one linear pass."""
        hits = sorted(self.search(text), key=lambda h: (h.start, h.end))
        if not hits:
            return text
        merged: list[list[int]] = [[hits[0].start, hits[0].end]]
        for hit in hits[1:]:
            if hit.start < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], hit.end)
            else:
                merged.append([hit.start, hit.end])
        out: list[str] = []
        cursor = 0
        for start, end in merged:
            out.append(text[cursor:start])
            out.append(replacement)
            cursor = end
        out.append(text[cursor:])
        return "".join(out)


def shannon_entropy(token: str) -> float:
    """Compute Shannon entropy H = -sum(p * log2(p)) in bits per character."""
    if not token:
        return 0.0
    n = len(token)
    counts = Counter(token)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def find_high_entropy_tokens(text: str, *, min_len: int = 20, min_entropy: float = 4.0) -> list[str]:
    """Return candidate secret tokens with length >= min_len and entropy >= min_entropy."""
    hits: list[str] = []
    for match in _TOKEN_RE.finditer(text):
        tok = match.group(0)
        if len(tok) >= min_len and shannon_entropy(tok) >= min_entropy:
            hits.append(tok)
    return hits
