"""DIP-0051 Remote Space HTTP Client.

Minimal, stdlib-only (``urllib.request``) client for remote Datacore spaces:

- Discovery manifest: ``GET /.well-known/datacore-space``
- Briefing: ``GET /api/space/v1/briefing?date=YYYY-MM-DD``
- Tasks & decisions: ``GET/POST /api/space/v1/tasks``, ``GET/POST /api/space/v1/decisions``
- Knowledge: ``GET /api/space/v1/knowledge/search?q=...``, ``GET /api/space/v1/knowledge/{id}``
- Artifacts: ``GET/PUT /api/space/v1/artifacts/{id}`` (SHA-256 ``ETag`` / ``If-Match``)
- Delegation: ``POST /api/space/v1/delegate``
- Ledger: ``GET /api/space/v1/ledger/events``

Authentication tokens come solely from a caller-supplied ``token_provider``
callable — this module never reads ``.env`` files or persisted secret stores.
Optional read-only TTL caching writes ephemeral files under
``.datacore/cache/remote/`` and automatically purges the cache on any HTTP
401/403 authentication failure (instant revocation semantics).
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen


class RemoteSpaceError(Exception):
    """Base error for DIP-0051 remote space operations."""

    def __init__(self, message: str, *, status_code: int | None = None, detail: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


class RemoteAuthError(RemoteSpaceError):
    """Raised on HTTP 401 or 403 responses after purging any ephemeral cache."""


class RemoteConflictError(RemoteSpaceError):
    """Raised on HTTP 412 Precondition Failed (``If-Match`` ETag mismatch)."""


@dataclass(frozen=True)
class RemoteArtifact:
    """An artifact fetched from or stored in a remote space."""

    artifact_id: str
    data: bytes
    etag: str | None = None
    content_type: str = "application/octet-stream"

    @property
    def text(self) -> str:
        return self.data.decode("utf-8")

    def json(self) -> Any:
        return json.loads(self.data.decode("utf-8"))


def _default_cache_root() -> Path:
    base = Path(os.environ.get("DATACORE_ROOT", Path.home() / "Data"))
    return base / ".datacore" / "cache" / "remote"


def _validate_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("base_url must be a non-empty http(s) URL")
    cleaned = base_url.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url must be a valid http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url must not embed credentials")
    return cleaned


def _merge_payload(
    primary: dict[str, Any] | str | None,
    fields: dict[str, Any],
    *,
    string_key: str,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if isinstance(primary, dict):
        body.update(primary)
    elif isinstance(primary, str):
        body[string_key] = primary
    elif primary is not None:
        raise TypeError(f"expected dict, str, or None; got {type(primary).__name__}")
    body.update(fields)
    return body


def _extract_error_detail(body: bytes) -> str:
    if not body:
        return ""
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            return str(parsed.get("detail") or parsed.get("error") or parsed.get("message") or "")
    except (ValueError, UnicodeError):
        pass
    return body.decode("utf-8", errors="replace").strip()[:200]


class RemoteSpaceClient:
    """HTTP client implementing DIP-0051 Remote Space Protocol."""

    def __init__(
        self,
        base_url: str,
        *,
        token_provider: Callable[[], str | None] | None = None,
        cache_dir: Path | str | None = None,
        cache_ttl_seconds: int = 0,
        timeout: float = 15.0,
        space_id: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.base_url = _validate_base_url(base_url)
        self._token_provider = token_provider
        if isinstance(cache_ttl_seconds, bool) or not isinstance(cache_ttl_seconds, int) or cache_ttl_seconds < 0:
            raise ValueError("cache_ttl_seconds must be a non-negative integer")
        self.cache_ttl_seconds = cache_ttl_seconds
        self.timeout = float(timeout)
        self._clock = clock

        url_hash = hashlib.sha256(self.base_url.encode("utf-8")).hexdigest()[:16]
        slug = (space_id or url_hash).strip()
        safe_slug = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in slug) or url_hash
        if cache_dir is not None:
            self._cache_dir = Path(cache_dir) / safe_slug
        elif cache_ttl_seconds > 0:
            self._cache_dir = _default_cache_root() / safe_slug
        else:
            self._cache_dir = None

    @classmethod
    def from_space(
        cls,
        space: Any,
        *,
        token_provider: Callable[[], str | None] | None = None,
        cache_dir: Path | str | None = None,
        cache_ttl_seconds: int | None = None,
        timeout: float = 15.0,
    ) -> "RemoteSpaceClient":
        """Construct a client from a ``spaces.Space`` instance."""
        if getattr(space, "type", None) != "remote" or not getattr(space, "remote_url", None):
            raise ValueError("space must be a remote space with remote_url configured")
        ttl = cache_ttl_seconds
        if ttl is None:
            ttl = 0
            cfg_path = Path(space.path) / ".datacore" / "config.yaml"
            if cfg_path.is_file():
                try:
                    import yaml
                    loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
                    remote = (
                        (loaded.get("space") or {}).get("remote")
                        or loaded.get("remote")
                        or {}
                    )
                    if isinstance(remote, dict) and isinstance(remote.get("cache_ttl_seconds"), int):
                        ttl = remote["cache_ttl_seconds"]
                except Exception:
                    ttl = 0
        return cls(
            space.remote_url,
            token_provider=token_provider,
            cache_dir=cache_dir,
            cache_ttl_seconds=ttl,
            timeout=timeout,
            space_id=getattr(space, "name", None),
        )

    @property
    def cache_dir(self) -> Path | None:
        return self._cache_dir

    def clear_cache(self) -> None:
        """Purge all ephemeral cached responses for this remote space."""
        if self._cache_dir is not None and self._cache_dir.exists():
            shutil.rmtree(self._cache_dir, ignore_errors=True)

    def _cache_file(self, cache_key: str) -> Path | None:
        if self._cache_dir is None or self.cache_ttl_seconds <= 0:
            return None
        digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
        return self._cache_dir / f"{digest}.json"

    def _read_cache(self, cache_key: str) -> tuple[bytes, dict[str, str]] | None:
        path = self._cache_file(cache_key)
        if path is None or not path.is_file():
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            if float(entry.get("expires_at", 0.0)) <= self._clock():
                path.unlink(missing_ok=True)
                return None
            body = base64.b64decode(entry["body_b64"].encode("ascii"))
            headers = {str(k).lower(): str(v) for k, v in (entry.get("headers") or {}).items()}
            return body, headers
        except (OSError, ValueError, KeyError, TypeError):
            path.unlink(missing_ok=True)
            return None

    def _write_cache(self, cache_key: str, body: bytes, headers: dict[str, str]) -> None:
        path = self._cache_file(cache_key)
        if path is None:
            return
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            entry = {
                "expires_at": self._clock() + self.cache_ttl_seconds,
                "headers": {k.lower(): v for k, v in headers.items()},
                "body_b64": base64.b64encode(body).decode("ascii"),
            }
            tmp_path = path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(entry, sort_keys=True), encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            pass

    def _invalidate_cache_key(self, cache_key: str) -> None:
        path = self._cache_file(cache_key)
        if path is not None:
            path.unlink(missing_ok=True)

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        use_cache: bool = False,
    ) -> tuple[int, bytes, dict[str, str]]:
        rel = path if path.startswith("/") else f"/{path}"
        if query:
            qs = urlencode([(k, v) for k, v in sorted(query.items()) if v is not None])
            if qs:
                rel = f"{rel}?{qs}"
        url = f"{self.base_url}{rel}"

        cache_key = f"{method.upper()} {rel}"
        if method.upper() == "GET" and use_cache and self.cache_ttl_seconds > 0:
            cached = self._read_cache(cache_key)
            if cached is not None:
                return 200, cached[0], cached[1]

        req_headers: dict[str, str] = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        if self._token_provider is not None:
            token = self._token_provider()
            if token:
                req_headers["Authorization"] = f"Bearer {token}"

        req = Request(url, data=body, headers=req_headers, method=method.upper())
        try:
            with urlopen(req, timeout=self.timeout) as resp:
                status = int(resp.status)
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except HTTPError as exc:
            status = int(exc.code)
            err_body = exc.read() if exc.fp is not None else b""
            detail = _extract_error_detail(err_body)
            if status in (401, 403):
                # Instant revocation semantics: purge local cache before raising.
                self.clear_cache()
                raise RemoteAuthError(
                    f"remote space authentication failed (HTTP {status})",
                    status_code=status,
                    detail=detail,
                ) from None
            if status == 412:
                raise RemoteConflictError(
                    f"remote artifact precondition failed (HTTP 412)",
                    status_code=status,
                    detail=detail,
                ) from None
            raise RemoteSpaceError(
                f"remote space request failed (HTTP {status}): {detail or exc.reason}",
                status_code=status,
                detail=detail,
            ) from None
        except URLError as exc:
            raise RemoteSpaceError(f"remote space unreachable: {exc.reason}") from None

        if method.upper() == "GET" and use_cache and self.cache_ttl_seconds > 0 and status == 200:
            self._write_cache(cache_key, raw, resp_headers)
        return status, raw, resp_headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        use_cache: bool = False,
    ) -> dict[str, Any]:
        body: bytes | None = None
        headers: dict[str, str] = {}
        if payload is not None:
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, raw, _ = self._request(
            method,
            path,
            query=query,
            body=body,
            headers=headers,
            use_cache=use_cache,
        )
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RemoteSpaceError(
                f"remote space returned invalid JSON (HTTP {status})",
                status_code=status,
            ) from exc
        if not isinstance(parsed, dict):
            raise RemoteSpaceError(
                f"remote space JSON response must be an object (got {type(parsed).__name__})",
                status_code=status,
            )
        return parsed

    # --- Discovery -----------------------------------------------------------

    def discover(self, *, use_cache: bool = True) -> dict[str, Any]:
        """Fetch ``GET /.well-known/datacore-space``."""
        return self._request_json("GET", "/.well-known/datacore-space", use_cache=use_cache)

    # --- 1. Briefing ---------------------------------------------------------

    def get_briefing(self, date: str | None = None, *, use_cache: bool = True) -> dict[str, Any]:
        """Fetch ``GET /api/space/v1/briefing`` (optionally for ``YYYY-MM-DD``)."""
        query = {"date": date} if date is not None else None
        return self._request_json("GET", "/api/space/v1/briefing", query=query, use_cache=use_cache)

    # --- 2. Tasks & Decisions ------------------------------------------------

    def list_tasks(self, *, use_cache: bool = True) -> dict[str, Any]:
        """Fetch ``GET /api/space/v1/tasks``."""
        return self._request_json("GET", "/api/space/v1/tasks", use_cache=use_cache)

    def create_task(
        self,
        task: dict[str, Any] | str | None = None,
        /,
        **fields: Any,
    ) -> dict[str, Any]:
        """Create a task via ``POST /api/space/v1/tasks``."""
        payload = _merge_payload(task, fields, string_key="title")
        result = self._request_json("POST", "/api/space/v1/tasks", payload=payload)
        self._invalidate_cache_key("GET /api/space/v1/tasks")
        return result

    def list_decisions(self, *, use_cache: bool = True) -> dict[str, Any]:
        """Fetch ``GET /api/space/v1/decisions``."""
        return self._request_json("GET", "/api/space/v1/decisions", use_cache=use_cache)

    def record_decision(
        self,
        decision: dict[str, Any] | str | None = None,
        /,
        **fields: Any,
    ) -> dict[str, Any]:
        """Record a decision via ``POST /api/space/v1/decisions``."""
        payload = _merge_payload(decision, fields, string_key="title")
        result = self._request_json("POST", "/api/space/v1/decisions", payload=payload)
        self._invalidate_cache_key("GET /api/space/v1/decisions")
        return result

    # --- 3. Knowledge --------------------------------------------------------

    def search_knowledge(
        self,
        query: str,
        *,
        limit: int | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Search space knowledge via ``GET /api/space/v1/knowledge/search?q=...``."""
        params: dict[str, str] = {"q": str(query)}
        if limit is not None:
            params["limit"] = str(int(limit))
        return self._request_json(
            "GET",
            "/api/space/v1/knowledge/search",
            query=params,
            use_cache=use_cache,
        )

    def get_knowledge(self, item_id: str, *, use_cache: bool = True) -> dict[str, Any]:
        """Fetch a single knowledge item via ``GET /api/space/v1/knowledge/{id}``."""
        encoded = quote(str(item_id), safe="")
        return self._request_json(
            "GET",
            f"/api/space/v1/knowledge/{encoded}",
            use_cache=use_cache,
        )

    def list_knowledge(
        self,
        *,
        since: str | None = None,
        kind: str | None = None,
        limit: int | None = None,
        use_cache: bool = False,
    ) -> dict[str, Any]:
        """List space knowledge items via ``GET /api/space/v1/knowledge``."""
        params: dict[str, str] = {}
        if since is not None:
            params["since"] = str(since)
        if kind is not None:
            params["kind"] = str(kind)
        if limit is not None:
            params["limit"] = str(int(limit))
        return self._request_json(
            "GET",
            "/api/space/v1/knowledge",
            query=params or None,
            use_cache=use_cache,
        )

    def put_knowledge(
        self,
        slug: str,
        *,
        title: str,
        body: str,
        kind: str = "page",
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        if_match: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a knowledge note via ``PUT /api/space/v1/knowledge/{slug}``."""
        encoded = quote(str(slug), safe="")
        path = f"/api/space/v1/knowledge/{encoded}"
        payload: dict[str, Any] = {
            "title": str(title),
            "body": str(body),
            "kind": str(kind),
            "tags": list(tags or []),
            "metadata": dict(metadata or {}),
            "attachments": list(attachments or []),
        }
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if if_match is not None:
            headers["If-Match"] = str(if_match)
        _, raw, resp_headers = self._request(
            "PUT",
            path,
            body=json.dumps(payload, sort_keys=True).encode("utf-8"),
            headers=headers,
        )
        self._invalidate_cache_key(f"GET {path}")
        self._invalidate_cache_key("GET /api/space/v1/knowledge")
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        if isinstance(parsed, dict) and resp_headers.get("etag") and "etag" not in parsed:
            parsed["etag"] = resp_headers["etag"]
        return parsed if isinstance(parsed, dict) else {"item": parsed}

    # --- 4. Artifacts (optimistic concurrency) -------------------------------

    def list_artifacts(
        self,
        *,
        limit: int | None = None,
        use_cache: bool = False,
    ) -> dict[str, Any]:
        """List artifact pointers (metadata & SHA-256 without binary download)."""
        params = {"limit": str(int(limit))} if limit is not None else None
        return self._request_json(
            "GET",
            "/api/space/v1/artifacts",
            query=params,
            use_cache=use_cache,
        )

    def get_sync_manifest(self, *, use_cache: bool = False) -> dict[str, Any]:
        """Fetch deterministic space sync manifest via ``GET /api/space/v1/sync/manifest``."""
        return self._request_json(
            "GET",
            "/api/space/v1/sync/manifest",
            use_cache=use_cache,
        )

    def get_artifact(self, artifact_id: str, *, use_cache: bool = True) -> RemoteArtifact:
        """Fetch ``GET /api/space/v1/artifacts/{id}`` along with its ``ETag``."""
        encoded = quote(str(artifact_id), safe="")
        _, raw, headers = self._request(
            "GET",
            f"/api/space/v1/artifacts/{encoded}",
            headers={"Accept": "*/*"},
            use_cache=use_cache,
        )
        return RemoteArtifact(
            artifact_id=str(artifact_id),
            data=raw,
            etag=headers.get("etag"),
            content_type=headers.get("content-type", "application/octet-stream"),
        )

    def put_artifact(
        self,
        artifact_id: str,
        data: bytes | str | dict[str, Any] | list[Any],
        if_match: str | None = None,
        *,
        content_type: str | None = None,
    ) -> RemoteArtifact:
        """Store ``PUT /api/space/v1/artifacts/{id}`` with optional ``If-Match``."""
        if isinstance(data, bytes):
            payload = data
            ct = content_type or "application/octet-stream"
        elif isinstance(data, str):
            payload = data.encode("utf-8")
            ct = content_type or "text/plain; charset=utf-8"
        elif isinstance(data, (dict, list)):
            payload = json.dumps(data, sort_keys=True).encode("utf-8")
            ct = content_type or "application/json"
        else:
            raise TypeError(f"unsupported artifact data type: {type(data).__name__}")

        req_headers: dict[str, str] = {"Content-Type": ct, "Accept": "*/*"}
        if if_match is not None:
            req_headers["If-Match"] = str(if_match)

        encoded = quote(str(artifact_id), safe="")
        path = f"/api/space/v1/artifacts/{encoded}"
        _, raw, resp_headers = self._request("PUT", path, body=payload, headers=req_headers)
        self._invalidate_cache_key(f"GET {path}")
        return RemoteArtifact(
            artifact_id=str(artifact_id),
            data=raw if raw else payload,
            etag=resp_headers.get("etag"),
            content_type=resp_headers.get("content-type", ct),
        )

    # --- 5. Delegation -------------------------------------------------------

    def delegate(
        self,
        request: dict[str, Any] | str | None = None,
        /,
        **fields: Any,
    ) -> dict[str, Any]:
        """Submit a delegation request via ``POST /api/space/v1/delegate``."""
        payload = _merge_payload(request, fields, string_key="task")
        return self._request_json("POST", "/api/space/v1/delegate", payload=payload)

    # --- 6. Ledger Events ----------------------------------------------------

    def list_ledger_events(
        self,
        since: str | None = None,
        *,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """Fetch ``GET /api/space/v1/ledger/events`` (optionally ``?since=...``)."""
        query = {"since": str(since)} if since is not None else None
        return self._request_json(
            "GET",
            "/api/space/v1/ledger/events",
            query=query,
            use_cache=use_cache,
        )
