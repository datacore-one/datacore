"""Tests for DIP-0051 Remote Space Protocol: spaces.py hierarchy/remote config + RemoteSpaceClient."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

LIB = Path(__file__).resolve().parents[1]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import spaces  # noqa: E402
from remote_space import (  # noqa: E402
    RemoteArtifact,
    RemoteAuthError,
    RemoteConflictError,
    RemoteSpaceClient,
    RemoteSpaceError,
)


def _write_marker(path: Path, text: str) -> Path:
    cfg = path / ".datacore" / "config.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text, encoding="utf-8")
    return cfg


# ---------------------------------------------------------------------------
# spaces.py: nested parent/children resolution, space_tree, remote config
# ---------------------------------------------------------------------------


def test_nested_spaces_compute_nearest_parent_and_space_tree(tmp_path: Path):
    _write_marker(tmp_path / "0-personal", "space:\n  name: personal\n  type: personal\n")
    _write_marker(tmp_path / "1-acme", "space:\n  name: acme\n  type: org\n")
    _write_marker(tmp_path / "1-acme" / "sales", "space:\n  name: sales\n  type: team\n")
    _write_marker(
        tmp_path / "1-acme" / "sales" / "enterprise",
        "space:\n  name: enterprise\n  type: remote\n  backend: http\n"
        "remote:\n  url: https://space.acme.example/sales/enterprise\n  auth: oidc\n  cache_ttl_seconds: 120\n",
    )
    _write_marker(tmp_path / "1-acme" / "engineering", "space:\n  name: engineering\n  type: team\n")

    found = {s.name: s for s in spaces.discover_spaces(tmp_path)}
    assert found["personal"].parent is None
    assert found["personal"].backend == "local"
    assert found["personal"].remote_url is None

    assert found["acme"].parent is None
    assert found["sales"].parent == "acme"
    assert found["engineering"].parent == "acme"
    assert found["enterprise"].parent == "sales"
    assert found["enterprise"].backend == "http"
    assert found["enterprise"].remote_url == "https://space.acme.example/sales/enterprise"

    tree = spaces.space_tree(tmp_path)
    assert [c.name for c in tree["acme"]] == ["engineering", "sales"]
    assert [c.name for c in tree["sales"]] == ["enterprise"]
    assert tree["enterprise"] == []
    assert tree["personal"] == []

    # Filtering by type still preserves parent computed against the full hierarchy.
    remotes = spaces.discover_spaces(tmp_path, types={"remote"})
    assert len(remotes) == 1
    assert remotes[0].name == "enterprise"
    assert remotes[0].parent == "sales"


def test_remote_space_supports_top_level_or_nested_remote_block(tmp_path: Path):
    _write_marker(
        tmp_path / "2-sales",
        "space:\n  name: sales\n  type: remote\n  parent: acme\n"
        "remote:\n  url: https://space.acme.example/sales\n  auth: oidc\n  cache_ttl_seconds: 60\n",
    )
    _write_marker(
        tmp_path / "3-ops",
        "space:\n  name: ops\n  type: remote\n  backend: http\n"
        "  remote:\n    url: https://space.acme.example/ops\n    auth: oidc\n",
    )

    found = {s.name: s for s in spaces.discover_spaces(tmp_path)}
    assert found["sales"].backend == "http"
    assert found["sales"].parent == "acme"
    assert found["sales"].remote_url == "https://space.acme.example/sales"
    assert found["ops"].backend == "http"
    assert found["ops"].remote_url == "https://space.acme.example/ops"


@pytest.mark.parametrize(
    "bad_yaml",
    [
        "space:\n  name: bad1\n  type: remote\nremote:\n  url: https://space.acme.example\n  token: leaked-tok\n",
        "space:\n  name: bad2\n  type: remote\nremote:\n  url: https://space.acme.example\n  password: leaked-pw\n",
        "space:\n  name: bad3\n  type: remote\nsecret: top-level-secret\nremote:\n  url: https://space.acme.example\n",
        "space:\n  name: bad4\n  type: remote\nremote:\n  url: https://space.acme.example\n  client_secret: leaked\n",
        "space:\n  name: bad5\n  type: remote\nremote:\n  url: https://space.acme.example\n  api_key: sk-123\n",
        "space:\n  name: bad6\n  type: remote\nremote:\n  url: https://alice:secret@space.acme.example\n",
        "space:\n  name: bad7\n  type: remote\nremote:\n  url: ftp://space.acme.example\n",
        "space:\n  name: bad8\n  type: remote\nremote:\n  url: https://space.acme.example\n  cache_ttl_seconds: -5\n",
    ],
)
def test_remote_space_rejects_embedded_secrets_and_invalid_remote_config(tmp_path: Path, bad_yaml: str):
    sp = tmp_path / "1-bad"
    _write_marker(sp, bad_yaml)

    # Diagnostic discovery skips malformed remote config; strict discovery refuses it.
    assert spaces.discover_spaces(tmp_path, include_legacy=False) == []
    with pytest.raises(ValueError):
        spaces.discover_spaces(tmp_path, reject_invalid=True)


# ---------------------------------------------------------------------------
# Local ThreadingHTTPServer mock implementing DIP-0051
# ---------------------------------------------------------------------------


class _MockRemoteSpaceState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.request_count = 0
        self.revoked_tokens: set[str] = set()
        self.valid_tokens: dict[str, list[str]] = {
            "sales-token": ["sales"],
            "admin-token": ["sales", "engineering"],
        }
        self.tasks: list[dict] = [
            {"id": "tsk-1", "title": "Prepare Q4 proposal", "state": "NEXT"},
        ]
        self.decisions: list[dict] = [
            {"id": "dec-1", "title": "Standardize quote templates", "status": "approved"},
        ]
        self.knowledge: dict[str, dict] = {
            "kn-1": {
                "id": "kn-1",
                "title": "Enterprise Pricing Playbook",
                "content": "Annual tier discounts require director sign-off.",
                "tags": ["sales", "pricing"],
            },
            "kn-2": {
                "id": "kn-2",
                "title": "Onboarding Checklist",
                "content": "Provision workspace and assign buddy.",
                "tags": ["ops"],
            },
        }
        initial_doc = b'{"quarter": "Q4", "target": 100}'
        self.artifacts: dict[str, tuple[bytes, str, str]] = {
            "plan.json": (initial_doc, self._etag(initial_doc), "application/json"),
        }
        self.delegations: list[dict] = []
        self.events: list[dict] = [
            {"id": "evt-1", "ts": "2026-12-14T08:00:00Z", "actor": "alice@acme.example", "type": "task.created"},
            {"id": "evt-2", "ts": "2026-12-14T09:00:00Z", "actor": "bob@acme.example", "type": "decision.recorded"},
        ]

    @staticmethod
    def _etag(data: bytes) -> str:
        return f'"sha256:{hashlib.sha256(data).hexdigest()}"'


def _make_handler(state: _MockRemoteSpaceState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: dict, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> tuple[str | None, list[str] | None]:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                self._send_json(401, {"error": "unauthorized", "detail": "missing bearer token"})
                return None, None
            token = auth[len("Bearer "):].strip()
            with state.lock:
                if token in state.revoked_tokens or token not in state.valid_tokens:
                    status = 401 if token in state.revoked_tokens or token == "expired-token" else 403
                    self._send_json(status, {"error": "revoked", "detail": "token rejected"})
                    return None, None
                return token, list(state.valid_tokens[token])

        def do_GET(self) -> None:  # noqa: N802
            with state.lock:
                state.request_count += 1
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            token, allowed_children = self._check_auth()
            if token is None:
                return

            if path == "/.well-known/datacore-space":
                all_children = {
                    "sales": {
                        "name": "sales",
                        "type": "remote",
                        "url": f"http://127.0.0.1:{self.server.server_port}/sales",
                    },
                    "engineering": {
                        "name": "engineering",
                        "type": "remote",
                        "url": f"http://127.0.0.1:{self.server.server_port}/engineering",
                    },
                }
                self._send_json(
                    200,
                    {
                        "protocol_version": "1.0",
                        "space": {"name": "acme", "type": "remote", "parent": None},
                        "children": [all_children[c] for c in allowed_children if c in all_children],
                        "oidc": {"issuer": "https://id.acme.example", "client_id": "datacore-cli"},
                        "memory": {"url": "https://memory.acme.example/v1", "scopes": ["org:acme"]},
                        "capabilities": [
                            "briefing", "tasks", "decisions", "knowledge", "artifacts", "delegate", "ledger",
                        ],
                    },
                )
                return

            if path == "/api/space/v1/briefing":
                date = (qs.get("date") or ["2026-12-14"])[0]
                self._send_json(200, {"space": "acme", "date": date, "summary": f"Briefing for {date}"})
                return

            if path == "/api/space/v1/tasks":
                with state.lock:
                    self._send_json(200, {"tasks": list(state.tasks)})
                return

            if path == "/api/space/v1/decisions":
                with state.lock:
                    self._send_json(200, {"decisions": list(state.decisions)})
                return

            if path == "/api/space/v1/knowledge/search":
                q = (qs.get("q") or [""])[0].lower()
                with state.lock:
                    hits = [
                        {"id": item["id"], "title": item["title"], "snippet": item["content"]}
                        for item in state.knowledge.values()
                        if q in item["title"].lower() or q in item["content"].lower()
                    ]
                self._send_json(200, {"query": q, "results": hits})
                return

            if path.startswith("/api/space/v1/knowledge/"):
                item_id = unquote(path[len("/api/space/v1/knowledge/"):])
                with state.lock:
                    item = state.knowledge.get(item_id)
                if item is None:
                    self._send_json(404, {"error": "not_found"})
                    return
                self._send_json(200, item)
                return

            if path.startswith("/api/space/v1/artifacts/"):
                art_id = unquote(path[len("/api/space/v1/artifacts/"):])
                with state.lock:
                    entry = state.artifacts.get(art_id)
                if entry is None:
                    self._send_json(404, {"error": "not_found"})
                    return
                data, etag, ct = entry
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/space/v1/ledger/events":
                since = (qs.get("since") or [None])[0]
                with state.lock:
                    events = list(state.events)
                if since:
                    idx = next((i for i, e in enumerate(events) if e["id"] == since), -1)
                    events = events[idx + 1:] if idx >= 0 else events
                self._send_json(200, {"events": events})
                return

            self._send_json(404, {"error": "unknown_endpoint"})

        def do_POST(self) -> None:  # noqa: N802
            with state.lock:
                state.request_count += 1
            parsed = urlsplit(self.path)
            path = parsed.path

            token, _ = self._check_auth()
            if token is None:
                return

            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            if path == "/api/space/v1/tasks":
                with state.lock:
                    created = {"id": f"tsk-{len(state.tasks) + 1}", "state": "TODO", **payload}
                    state.tasks.append(created)
                self._send_json(201, created)
                return

            if path == "/api/space/v1/decisions":
                with state.lock:
                    created = {"id": f"dec-{len(state.decisions) + 1}", "status": "proposed", **payload}
                    state.decisions.append(created)
                self._send_json(201, created)
                return

            if path == "/api/space/v1/delegate":
                with state.lock:
                    record = {"delegation_id": f"del-{len(state.delegations) + 1}", "status": "queued", **payload}
                    state.delegations.append(record)
                self._send_json(202, record)
                return

            self._send_json(404, {"error": "unknown_endpoint"})

        def do_PUT(self) -> None:  # noqa: N802
            with state.lock:
                state.request_count += 1
            parsed = urlsplit(self.path)
            path = parsed.path

            token, _ = self._check_auth()
            if token is None:
                return

            if not path.startswith("/api/space/v1/artifacts/"):
                self._send_json(404, {"error": "unknown_endpoint"})
                return

            art_id = unquote(path[len("/api/space/v1/artifacts/"):])
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b""
            ct = self.headers.get("Content-Type", "application/octet-stream")
            if_match = self.headers.get("If-Match")

            with state.lock:
                existing = state.artifacts.get(art_id)
                if if_match is not None:
                    current_etag = existing[1] if existing else None
                    if current_etag != if_match:
                        self._send_json(412, {"error": "precondition_failed", "detail": "etag mismatch"})
                        return
                new_etag = state._etag(raw)
                state.artifacts[art_id] = (raw, new_etag, ct)

            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("ETag", new_etag)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return Handler


@pytest.fixture
def remote_server():
    state = _MockRemoteSpaceState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()


def test_dip0051_all_six_endpoints_and_authorized_children(remote_server, tmp_path: Path):
    base_url, _state = remote_server

    # Caller with sales-token sees only authorized 'sales' child.
    sales_client = RemoteSpaceClient(base_url, token_provider=lambda: "sales-token")
    manifest = sales_client.discover()
    assert manifest["protocol_version"] == "1.0"
    assert [c["name"] for c in manifest["children"]] == ["sales"]
    assert manifest["oidc"]["issuer"] == "https://id.acme.example"
    assert manifest["memory"]["scopes"] == ["org:acme"]

    # Caller with admin-token sees both 'sales' and 'engineering'.
    admin_client = RemoteSpaceClient(base_url, token_provider=lambda: "admin-token")
    admin_manifest = admin_client.discover()
    assert [c["name"] for c in admin_manifest["children"]] == ["sales", "engineering"]

    # 1. Briefing
    briefing = sales_client.get_briefing(date="2026-12-14")
    assert briefing["date"] == "2026-12-14"
    assert "2026-12-14" in briefing["summary"]

    # 2. Tasks & Decisions
    assert len(sales_client.list_tasks()["tasks"]) == 1
    created_task = sales_client.create_task("Send revised quote", priority="A")
    assert created_task["id"] == "tsk-2"
    assert created_task["title"] == "Send revised quote"
    assert len(sales_client.list_tasks()["tasks"]) == 2

    assert len(sales_client.list_decisions()["decisions"]) == 1
    created_dec = sales_client.record_decision("Adopt annual billing default", rationale="Reduces churn")
    assert created_dec["id"] == "dec-2"
    assert len(sales_client.list_decisions()["decisions"]) == 2

    # 3. Knowledge search & retrieval
    search = sales_client.search_knowledge("pricing")
    assert [r["id"] for r in search["results"]] == ["kn-1"]
    doc = sales_client.get_knowledge("kn-1")
    assert doc["title"] == "Enterprise Pricing Playbook"

    # 4. Artifacts + SHA-256 ETag / If-Match optimistic concurrency
    art = sales_client.get_artifact("plan.json")
    assert isinstance(art, RemoteArtifact)
    assert art.json() == {"quarter": "Q4", "target": 100}
    assert art.etag is not None and art.etag.startswith('"sha256:')

    updated = sales_client.put_artifact("plan.json", {"quarter": "Q4", "target": 125}, if_match=art.etag)
    assert updated.etag is not None and updated.etag != art.etag
    assert sales_client.get_artifact("plan.json").json()["target"] == 125

    # Stale ETag MUST raise RemoteConflictError (HTTP 412)
    with pytest.raises(RemoteConflictError) as exc_info:
        sales_client.put_artifact("plan.json", {"quarter": "Q4", "target": 999}, if_match=art.etag)
    assert exc_info.value.status_code == 412
    assert sales_client.get_artifact("plan.json").json()["target"] == 125

    # 5. Delegation
    delegation = sales_client.delegate("Summarize Q4 closed deals", target_role="sales-analyst")
    assert delegation["delegation_id"] == "del-1"
    assert delegation["status"] == "queued"

    # 6. Ledger events
    all_events = sales_client.list_ledger_events()["events"]
    assert [e["id"] for e in all_events] == ["evt-1", "evt-2"]
    after_first = sales_client.list_ledger_events(since="evt-1")["events"]
    assert [e["id"] for e in after_first] == ["evt-2"]

    # from_space integration with spaces.py
    _write_marker(
        tmp_path / "1-acme-remote",
        f"space:\n  name: acme\n  type: remote\n  backend: http\n"
        f"remote:\n  url: {base_url}\n  auth: oidc\n  cache_ttl_seconds: 60\n",
    )
    discovered = spaces.discover_spaces(tmp_path, types={"remote"})[0]
    from_space_client = RemoteSpaceClient.from_space(
        discovered,
        token_provider=lambda: "sales-token",
        cache_dir=tmp_path / "cache",
    )
    assert from_space_client.cache_ttl_seconds == 60
    assert from_space_client.discover()["space"]["name"] == "acme"


def test_ephemeral_ttl_cache_hit_and_401_instant_revocation_wipe(remote_server, tmp_path: Path):
    base_url, state = remote_server
    now = [1_000_000.0]
    current_token = ["sales-token"]
    cache_root = tmp_path / "remote-cache"

    client = RemoteSpaceClient(
        base_url,
        token_provider=lambda: current_token[0],
        cache_dir=cache_root,
        cache_ttl_seconds=300,
        space_id="acme-sales",
        clock=lambda: now[0],
    )

    # First call hits server and writes cache file.
    first = client.get_briefing(date="2026-12-14")
    assert first["date"] == "2026-12-14"
    assert state.request_count == 1
    cached_files = list(client.cache_dir.glob("*.json"))
    assert len(cached_files) == 1

    # Second call within TTL is served from cache (server request_count unchanged!).
    second = client.get_briefing(date="2026-12-14")
    assert second == first
    assert state.request_count == 1

    # Advance clock past TTL -> refetches from server.
    now[0] += 301.0
    third = client.get_briefing(date="2026-12-14")
    assert third == first
    assert state.request_count == 2

    # Populate a second cached endpoint so we verify revocation wipes ALL cached entries.
    client.list_tasks()
    assert state.request_count == 3
    assert len(list(client.cache_dir.glob("*.json"))) == 2

    # Revoke token on the server!
    with state.lock:
        state.revoked_tokens.add("sales-token")

    # Any uncached call (or cache-bypassed call) gets HTTP 401 -> wipes ENTIRE cache immediately.
    with pytest.raises(RemoteAuthError) as auth_exc:
        client.list_decisions()
    assert auth_exc.value.status_code == 401
    assert not client.cache_dir.exists()

    # Subsequent call to previously-cached briefing MUST NOT serve stale cache; fails with 401.
    with pytest.raises(RemoteAuthError):
        client.get_briefing(date="2026-12-14")


def test_remote_client_rejects_url_with_embedded_credentials():
    with pytest.raises(ValueError, match="credentials"):
        RemoteSpaceClient("https://alice:secret@space.acme.example")


def test_remote_client_404_raises_remote_space_error(remote_server):
    base_url, _ = remote_server
    client = RemoteSpaceClient(base_url, token_provider=lambda: "sales-token")
    with pytest.raises(RemoteSpaceError) as exc_info:
        client.get_knowledge("does-not-exist")
    assert exc_info.value.status_code == 404
