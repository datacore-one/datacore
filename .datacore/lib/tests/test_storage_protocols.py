"""Tests for Datacore 3.0 storage Protocols and datacore-core packaging."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from algos.capability import (
    CapabilityError,
    NonceRegistry,
    NonceStore,
    generate_ed25519_keypair,
    sign_ed25519,
    sign_hmac,
    verify_ed25519,
    verify_hmac,
)
from algos.scheduler import Lease, LeaseTable
from algos.storage import LeaseStore, ResultPublisher
from result_publish import FencedPublishError, LeaseAuthority


class MemoryNonceStore:
    """Simulated enterprise NonceStore (e.g. PostgreSQL UNIQUE constraint)."""

    def __init__(self) -> None:
        self.consumed: set[str] = set()

    def consume(self, nonce: str) -> None:
        if nonce in self.consumed:
            raise ValueError(f"duplicate nonce: {nonce}")
        self.consumed.add(nonce)


class FailingNonceStore:
    def consume(self, nonce: str) -> None:
        raise RuntimeError("db connection lost")


class MemoryLeaseStore:
    """Simulated external LeaseStore wrapping pure LeaseTable."""

    def __init__(self) -> None:
        self._table = LeaseTable()

    def acquire(
        self, task_id: str, *, holder: str, ttl: float = 3600.0, now: float | None = None
    ) -> Lease | None:
        ts = 0.0 if now is None else now
        return self._table.acquire(task_id, holder=holder, now=ts, ttl=ttl)

    def current(self, task_id: str) -> Lease | None:
        return self._table._leases.get(task_id)

    def validate(
        self, task_id: str, *, holder: str, fencing_token: int, now: float | None = None
    ) -> bool:
        ts = 0.0 if now is None else now
        return self._table.validate_write(
            task_id, holder=holder, fencing_token=fencing_token, now=ts
        )


class CustomPublisher:
    def __init__(self) -> None:
        self.written: dict[str, bytes] = {}

    def publish_bytes(
        self,
        task_id: str,
        destination: str | Path,
        content: bytes,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> str:
        key = f"{task_id}:{destination}"
        self.written[key] = content
        return key

    def publish_text(
        self,
        task_id: str,
        destination: str | Path,
        text: str,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> str:
        return self.publish_bytes(
            task_id, destination, text.encode("utf-8"),
            holder=holder, fencing_token=fencing_token, now=now,
        )

    def publish_file(
        self,
        task_id: str,
        source: str | Path,
        destination: str | Path,
        *,
        holder: str,
        fencing_token: int,
        now: float | None = None,
    ) -> str:
        return self.publish_bytes(
            task_id, destination, Path(source).read_bytes(),
            holder=holder, fencing_token=fencing_token, now=now,
        )


def test_runtime_protocol_conformance(tmp_path: Path) -> None:
    assert isinstance(NonceRegistry(db_path=":memory:"), NonceStore)
    assert isinstance(MemoryNonceStore(), NonceStore)
    auth = LeaseAuthority(tmp_path)
    assert isinstance(auth, LeaseStore)
    assert isinstance(auth, ResultPublisher)
    assert isinstance(MemoryLeaseStore(), LeaseStore)
    assert isinstance(CustomPublisher(), ResultPublisher)


def test_injected_nonce_store_via_registry_and_direct(tmp_path: Path) -> None:
    priv, pub = generate_ed25519_keypair()
    store = MemoryNonceStore()
    registry = NonceRegistry(db_path=tmp_path / "should_not_exist.db", store=store)

    tok1 = sign_ed25519(priv, actor="agent", action="deploy", scope="prod", expires_at=2000.0)
    claims = verify_ed25519(
        pub, tok1, expected_action="deploy", expected_scope="prod", now=1000.0, nonces=registry
    )
    assert claims.nonce in store.consumed
    assert not (tmp_path / "should_not_exist.db").exists()

    with pytest.raises(CapabilityError, match="nonce store error"):
        verify_ed25519(
            pub, tok1, expected_action="deploy", expected_scope="prod", now=1000.0, nonces=registry
        )

    # Direct NonceStore injection without NonceRegistry wrapper
    tok2 = sign_hmac(b"secret", actor="agent", action="write", scope="s1", expires_at=2000.0)
    verify_hmac(
        b"secret", tok2, expected_action="write", expected_scope="s1", now=1000.0, nonces=store
    )
    with pytest.raises(CapabilityError, match="nonce store error"):
        verify_hmac(
            b"secret", tok2, expected_action="write", expected_scope="s1", now=1000.0, nonces=store
        )


def test_failing_nonce_store_fails_closed() -> None:
    tok = sign_hmac(b"k", actor="a", action="x", scope="s", expires_at=2000.0)
    with pytest.raises(CapabilityError, match="db connection lost"):
        verify_hmac(
            b"k", tok, expected_action="x", expected_scope="s", now=1000.0, nonces=FailingNonceStore()
        )


def test_injected_lease_store_fences_publication_without_local_lease_file(tmp_path: Path) -> None:
    store = MemoryLeaseStore()
    auth = LeaseAuthority(tmp_path, lease_store=store)

    lease1 = auth.acquire("t-1", holder="w1", ttl=60.0, now=100.0)
    assert lease1 is not None and lease1.fencing_token == 1
    assert auth.current("t-1") == lease1
    assert auth.validate("t-1", holder="w1", fencing_token=1, now=150.0) is True

    # Expire lease1, acquire lease2 with higher fence
    lease2 = auth.acquire("t-1", holder="w2", ttl=60.0, now=200.0)
    assert lease2 is not None and lease2.fencing_token == 2

    dest = tmp_path / "out.md"
    with pytest.raises(FencedPublishError):
        auth.publish_text("t-1", dest, "stale", holder="w1", fencing_token=1, now=210.0)
    assert not dest.exists()

    written = auth.publish_text("t-1", dest, "fresh", holder="w2", fencing_token=2, now=210.0)
    assert written.read_text(encoding="utf-8") == "fresh"
    assert not auth.state_path.exists()


def test_pyproject_metadata_and_modules_exist() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    lib_dir = Path(__file__).resolve().parents[1]
    pyproject = repo_root / "pyproject.toml"
    assert pyproject.is_file()
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert data["project"]["name"] == "datacore-core"
    assert data["project"]["version"] == "3.0.0"
    py_modules = data["tool"]["setuptools"]["py-modules"]
    missing = [m for m in py_modules if not (lib_dir / f"{m}.py").is_file()]
    assert not missing, f"Missing py-modules in .datacore/lib: {missing}"
