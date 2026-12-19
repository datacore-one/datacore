"""Thin storage Protocol interfaces for Datacore 3.0 primitives.

Pure Functional Core — zero I/O, zero backend coupling. Solo Datacore uses
local SQLite / file-locked JSON implementations; enterprise hosts (such as
PostgreSQL-backed deployments) inject their own implementations of these
Protocols without forking core verification or fencing logic.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Protocol, runtime_checkable

from .scheduler import Lease


@runtime_checkable
class NonceStore(Protocol):
    """Single-use capability nonce store (replay protection).

    Implementations MUST durably record ``nonce`` atomically on first use and
    raise an exception (``CapabilityError`` or ``ValueError``) if ``nonce`` has
    already been consumed or if persistence fails.
    """

    def consume(self, nonce: str) -> None: ...


@runtime_checkable
class LeaseStore(Protocol):
    """Task lease authority issuing monotonic fencing tokens."""

    def acquire(
        self,
        task_id: str,
        *,
        holder: str,
        ttl: float = 3600.0,
        now: float | None = None,
    ) -> Lease | None: ...

    def current(self, task_id: str) -> Lease | None: ...

    def validate(
        self,
        task_id: str,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> bool: ...

    def commit_fenced(
        self,
        task_id: str,
        *,
        holder: str,
        fencing_token: int,
        commit: Callable[[], None],
        now: float | None = None,
    ) -> bool:
        """Atomically validate lease authority and execute ``commit()`` under the store's lock/transaction."""
        ...


@runtime_checkable
class ResultPublisher(Protocol):
    """Fenced saved-result publisher checking lease authority before commit."""

    def publish_bytes(
        self,
        task_id: str,
        destination: str | Path,
        content: bytes,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> Path | str: ...

    def publish_text(
        self,
        task_id: str,
        destination: str | Path,
        text: str,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> Path | str: ...

    def publish_file(
        self,
        task_id: str,
        source: str | Path,
        destination: str | Path,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> Path | str: ...
