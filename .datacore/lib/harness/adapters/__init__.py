"""Thin Datacore governance adapters for every supported agent harness."""
from __future__ import annotations

from .antigravity import AntigravityAdapter
from .base import BaseAdapter
from .claude import ClaudeCodeAdapter
from .dsh import DshAdapter
from .hermes import HermesAdapter
from .openclaw import OpenClawAdapter

ADAPTERS: dict[str, type[BaseAdapter]] = {
    "hermes": HermesAdapter,
    "dsh": DshAdapter,
    "openclaw": OpenClawAdapter,
    "claude": ClaudeCodeAdapter,
    "antigravity": AntigravityAdapter,
}

__all__ = [
    "ADAPTERS",
    "AntigravityAdapter",
    "BaseAdapter",
    "ClaudeCodeAdapter",
    "DshAdapter",
    "HermesAdapter",
    "OpenClawAdapter",
]
