"""Cryptographic Capability Tokens / Signed Envelopes (Ed25519 + HMAC-SHA256)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .storage import NonceStore

__all__ = [
    "CapabilityClaims",
    "CapabilityError",
    "NonceRegistry",
    "NonceStore",
    "generate_ed25519_keypair",
    "hash_action",
    "sign_ed25519",
    "sign_hmac",
    "verify_ed25519",
    "verify_hmac",
]


class CapabilityError(ValueError):
    """Raised whenever a capability token is malformed, expired, replayed, or forged."""


@dataclass(frozen=True)
class CapabilityClaims:
    actor: str
    action_hash: str
    scope: str
    expires_at: float
    nonce: str


def _default_nonce_db() -> Path:
    explicit = os.environ.get("DATACORE_CAPABILITY_NONCE_DB", "").strip()
    if explicit:
        if explicit == ":memory:" or explicit.startswith("file::memory:"):
            raise CapabilityError("DATACORE_CAPABILITY_NONCE_DB cannot be in-memory")
        return Path(explicit)
    root = os.environ.get("DATACORE_ROOT", "").strip()
    base = Path(root) / ".datacore" if root else Path.home() / ".datacore"
    return base / "state" / "capability_nonces.db"


@dataclass
class NonceRegistry:
    """Durable single-use nonce registry preventing token replay across restarts."""

    db_path: Path | str | None = None
    store: NonceStore | None = None
    _seen: set[str] = field(default_factory=set)

    def _consume_durable(self, path: Path, nonce: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
            try:
                conn.execute("CREATE TABLE IF NOT EXISTS consumed_nonces (nonce TEXT PRIMARY KEY)")
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT INTO consumed_nonces(nonce) VALUES (?)", (nonce,))
                conn.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                raise CapabilityError(f"capability nonce already consumed: {nonce}") from exc
            finally:
                conn.close()
        except CapabilityError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise CapabilityError(f"durable nonce store error: {exc}") from exc

    def consume(self, nonce: str) -> None:
        if self.store is not None:
            _consume_with_store(self.store, nonce)
            return
        if self.db_path is not None and str(self.db_path) == ":memory:":
            if nonce in self._seen:
                raise CapabilityError(f"capability nonce already consumed: {nonce}")
            self._seen.add(nonce)
            return
        target = _default_nonce_db() if self.db_path is None else Path(self.db_path)
        self._consume_durable(target, nonce)
        self._seen.add(nonce)


def _consume_with_store(store: NonceStore, nonce: str) -> None:
    try:
        res = store.consume(nonce)
    except CapabilityError:
        raise
    except Exception as exc:
        raise CapabilityError(f"nonce store error: {exc}") from exc
    if res is not None:
        raise CapabilityError("nonce store consume() must return None")


def hash_action(action: str) -> str:
    return hashlib.sha256(action.encode("utf-8")).hexdigest()


def generate_ed25519_keypair() -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    priv = Ed25519PrivateKey.generate()
    return priv, priv.public_key()


def _encode_claims(actor: str, action: str, scope: str, expires_at: float, nonce: str | None) -> bytes:
    claims = CapabilityClaims(
        actor=actor,
        action_hash=hash_action(action),
        scope=scope,
        expires_at=expires_at,
        nonce=nonce or secrets.token_hex(16),
    )
    return json.dumps(asdict(claims), sort_keys=True, separators=(",", ":")).encode("utf-8")


def _pack(alg: str, payload: bytes, sig: bytes) -> str:
    p_b64 = base64.urlsafe_b64encode(payload).decode("ascii")
    s_b64 = base64.urlsafe_b64encode(sig).decode("ascii")
    return f"{alg}.{p_b64}.{s_b64}"


def _unpack(token: str, expected_alg: str) -> tuple[bytes, bytes]:
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != expected_alg:
        raise CapabilityError(f"invalid {expected_alg} capability envelope")
    try:
        return base64.urlsafe_b64decode(parts[1]), base64.urlsafe_b64decode(parts[2])
    except Exception as exc:
        raise CapabilityError(f"corrupt base64 envelope: {exc}") from exc


def _decode_claims(payload: bytes) -> CapabilityClaims:
    try:
        data = json.loads(payload.decode("utf-8"))
        claims = CapabilityClaims(**data)
    except Exception as exc:
        raise CapabilityError(f"malformed capability claims: {exc}") from exc
    str_fields = (claims.actor, claims.action_hash, claims.scope, claims.nonce)
    if not all(isinstance(v, str) for v in str_fields) or not claims.nonce:
        raise CapabilityError("malformed capability claims: string fields required")
    exp = claims.expires_at
    if isinstance(exp, bool) or not isinstance(exp, (int, float)) or not math.isfinite(exp):
        raise CapabilityError("malformed capability claims: expires_at must be finite numeric")
    return claims


def _check_claims(
    payload: bytes,
    *,
    expected_action: str,
    expected_scope: str,
    now: float | None,
    nonces: NonceStore | None,
) -> CapabilityClaims:
    claims = _decode_claims(payload)
    ts = time.time() if now is None else now
    if claims.expires_at < ts:
        raise CapabilityError("capability token expired")
    if claims.scope != expected_scope:
        raise CapabilityError(f"scope mismatch: {claims.scope!r} != {expected_scope!r}")
    if not hmac.compare_digest(claims.action_hash, hash_action(expected_action)):
        raise CapabilityError("action hash mismatch (TOCTOU)")
    if nonces is not None:
        _consume_with_store(nonces, claims.nonce)
    return claims


def sign_ed25519(
    private_key: Ed25519PrivateKey,
    *,
    actor: str,
    action: str,
    scope: str,
    expires_at: float,
    nonce: str | None = None,
) -> str:
    payload = _encode_claims(actor, action, scope, expires_at, nonce)
    return _pack("ed25519", payload, private_key.sign(payload))


def verify_ed25519(
    public_key: Ed25519PublicKey,
    token: str,
    *,
    expected_action: str,
    expected_scope: str,
    now: float | None = None,
    nonces: NonceStore | None = None,
) -> CapabilityClaims:
    payload, sig = _unpack(token, "ed25519")
    try:
        public_key.verify(sig, payload)
    except InvalidSignature as exc:
        raise CapabilityError("invalid Ed25519 signature") from exc
    return _check_claims(payload, expected_action=expected_action, expected_scope=expected_scope, now=now, nonces=nonces)


def sign_hmac(
    key: bytes,
    *,
    actor: str,
    action: str,
    scope: str,
    expires_at: float,
    nonce: str | None = None,
) -> str:
    payload = _encode_claims(actor, action, scope, expires_at, nonce)
    sig = hmac.new(key, payload, hashlib.sha256).digest()
    return _pack("hs256", payload, sig)


def verify_hmac(
    key: bytes,
    token: str,
    *,
    expected_action: str,
    expected_scope: str,
    now: float | None = None,
    nonces: NonceStore | None = None,
) -> CapabilityClaims:
    payload, sig = _unpack(token, "hs256")
    expected_sig = hmac.new(key, payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected_sig):
        raise CapabilityError("invalid HMAC signature")
    return _check_claims(payload, expected_action=expected_action, expected_scope=expected_scope, now=now, nonces=nonces)
