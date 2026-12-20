"""Data models and YAML index abstractions for credential management (DIP-0018)."""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import yaml


@dataclass
class LocationEntry:
    path: str
    var_name: str
    primary: bool = False
    note: str = ""


@dataclass
class Credential:
    id: str
    name: str
    type: str
    security_tier: str
    category: str
    provider: str
    locations: List[LocationEntry]
    used_by: List[str] = field(default_factory=list)
    description: str = ""
    documentation: str = ""
    note: str = ""
    status: str = "active"
    extra: Dict = field(default_factory=dict)


@dataclass
class AuditIssue:
    severity: str
    credential_id: str
    message: str


@dataclass
class AuditResult:
    issues: List[AuditIssue] = field(default_factory=list)
    total_credentials: int = 0
    checked: int = 0

    @property
    def errors(self) -> List[AuditIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> List[AuditIssue]:
        return [i for i in self.issues if i.severity == "warning"]


@dataclass
class RotationEntry:
    provider: str
    provider_url: str
    env_var: str
    rotated_at: Optional[str] = None
    rotated_by: str = "unknown"
    next_rotation: Optional[str] = None
    status: str = "unknown"

    @property
    def credential(self) -> str:
        return self.env_var.lower().replace("_", "-")


PROVIDER_PATTERNS = {
    "ANTHROPIC": ("Anthropic", "https://console.anthropic.com/settings/keys"),
    "OPENAI": ("OpenAI", "https://platform.openai.com/api-keys"),
    "EXA": ("Exa", "https://dashboard.exa.ai/api-keys"),
    "SERPAPI": ("SerpAPI", "https://serpapi.com/manage-api-key"),
    "PERPLEXITY": ("Perplexity", "https://www.perplexity.ai/settings/api"),
    "POSTHOG": ("PostHog", "https://app.posthog.com/project/settings"),
    "GAMMA": ("Gamma", "https://gamma.app/settings"),
    "GEMINI": ("Google Gemini", "https://aistudio.google.com/apikey"),
    "ETHERSCAN": ("Etherscan", "https://etherscan.io/myapikey"),
    "ALCHEMY": ("Alchemy", "https://dashboard.alchemy.com/apps"),
    "APIFRAME": ("Apiframe", "https://apiframe.ai/dashboard"),
    "LATE": ("Late.dev", "https://late.dev/settings"),
    "TELEGRAM": ("Telegram", "https://t.me/BotFather"),
    "DO_": ("DigitalOcean", "https://cloud.digitalocean.com/account/api/tokens"),
    "XAI": ("x.ai", "https://console.x.ai/"),
    "X_": ("X / Twitter", "https://developer.x.com/en/portal/dashboard"),
    "JINA": ("Jina", "https://jina.ai/api-dashboard"),
    "MIDJOURNEY": ("Discord/Midjourney", "https://discord.com/app"),
}

ROTATION_DAYS = 90
NA_NOTICE_PREFIX = "creds get: n-a:"
VERIFY_CACHE_TTL_S = 600

GET_EPILOG = f"""\
outcomes (stdout carries the value only when it is served):
  ok         served, exit 0, stderr silent
  n-a        served, exit 0, and exactly one stderr line:
               {NA_NOTICE_PREFIX} <id>: served UNVERIFIED on stdout, exit 0 — <why>. ...
             n-a means "could not tell": no free probe by design (NO_PROBE),
             disabled by decision, or the provider was unreachable. It is
             never a pass. Callers that need a confirmed value use --strict.
  n-a        with --strict: NOT served, exit 3
  FAIL       the provider says the value is dead: NOT served, exit 1
  not found  not indexed or unresolvable: exit 1
  --no-verify  served, exit 0, no check made and no n-a line

an ok verdict is reused for {VERIFY_CACHE_TTL_S}s for the same value (sha256 match,
owner-only file ~/.datacore/state/creds-verified.json; DATACORE_CREDS_VERIFY_TTL,
0 disables). n-a and FAIL are never reused; `creds doctor` always asks the provider.
"""


class RotationIndex:
    """Manages credential rotation state in .datacore/state/credential-index.yaml."""

    def __init__(self, path: Path):
        self.path = path
        self.entries: List[RotationEntry] = []
        self._index: Dict[str, RotationEntry] = {}
        self._load()

    @staticmethod
    def _validate_raw_entries(data) -> list[dict]:
        if not isinstance(data, dict) or not isinstance(data.get("credentials"), list):
            raise ValueError("invalid rotation index; restore it before writing")
        rows = data["credentials"]
        names = [e.get("env_var") if isinstance(e, dict) else None for e in rows]
        if any(not isinstance(n, str) or not n for n in names) or len(set(names)) != len(names):
            raise ValueError("rotation entries require unique environment variable names")
        return rows

    def _load(self) -> None:
        try:
            self._source = self.path.read_bytes()
        except FileNotFoundError:
            self._source = None
        data = yaml.safe_load(self._source) if self._source is not None else {"credentials": []}
        rows = self._validate_raw_entries(data)
        self._document = data
        for entry in rows:
            item = RotationEntry(
                provider=entry.get("provider", ""),
                provider_url=entry.get("provider_url", ""),
                env_var=entry.get("env_var", ""),
                rotated_at=entry.get("rotated_at"),
                rotated_by=entry.get("rotated_by", "unknown"),
                next_rotation=entry.get("next_rotation"),
                status=entry.get("status", "unknown"),
            )
            self.entries.append(item)
            self._index[item.env_var] = item

    def _serialize_entries(self) -> list[dict]:
        existing = {
            e.get("env_var"): e for e in self._document.get("credentials", []) if isinstance(e, dict)
        }
        return [
            {
                **existing.get(e.env_var, {}),
                "credential": e.credential, "provider": e.provider,
                "provider_url": e.provider_url, "env_var": e.env_var,
                "rotated_at": e.rotated_at, "rotated_by": e.rotated_by,
                "next_rotation": e.next_rotation, "status": e.status,
            }
            for e in self.entries
        ]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            **self._document,
            "version": "1.0",
            "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "credentials": self._serialize_entries(),
        }
        from file_utils import atomic_write_text, file_lock
        with file_lock(self.path):
            try:
                current = self.path.read_bytes()
            except FileNotFoundError:
                current = None
            if current != self._source:
                raise ValueError("rotation index changed; reload before saving")
            text = yaml.safe_dump(data, default_flow_style=False, sort_keys=False)
            atomic_write_text(self.path, text)
            self._source = text.encode()
            self._document = data

    def get(self, env_var: str) -> Optional[RotationEntry]:
        return self._index.get(env_var)

    def upsert(self, entry: RotationEntry) -> None:
        for i, e in enumerate(self.entries):
            if e.env_var == entry.env_var:
                self.entries[i] = entry
                self._index[entry.env_var] = entry
                return
        self.entries.append(entry)
        self._index[entry.env_var] = entry

    def stale(self, days: int = ROTATION_DAYS) -> List[RotationEntry]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        result = []
        for e in self.entries:
            if not e.rotated_at:
                result.append(e)
                continue
            try:
                rotated = datetime.fromisoformat(e.rotated_at.replace("Z", "+00:00"))
                if rotated < cutoff:
                    result.append(e)
            except (ValueError, AttributeError):
                result.append(e)
        return result


class CredentialIndex:
    """Loads and queries the credential index YAML."""

    KNOWN_FIELDS = {
        "id", "name", "type", "security_tier", "category", "provider",
        "locations", "used_by", "description", "documentation", "note", "status",
    }

    def __init__(self, path: Path):
        self.path = path
        self.credentials: List[Credential] = []
        self.security_tiers: Dict = {}
        self.categories: Dict = {}
        self._load()

    def _load(self) -> None:
        with open(self.path) as f:
            data = yaml.safe_load(f) or {}
        self.security_tiers = data.get("security_tiers", {})
        self.categories = data.get("categories", {})
        for entry in data.get("credentials", []):
            if entry is None:
                continue
            self.credentials.append(self._parse_entry(entry))

    def _parse_entry(self, entry: dict) -> Credential:
        locations = [
            LocationEntry(
                path=loc.get("path", ""), var_name=loc.get("var_name", ""),
                primary=loc.get("primary", False), note=loc.get("note", ""),
            )
            for loc in entry.get("locations", [])
        ]
        extra = {k: v for k, v in entry.items() if k not in self.KNOWN_FIELDS}
        return Credential(
            id=entry.get("id", "unknown"), name=entry.get("name", ""),
            type=entry.get("type", ""),
            security_tier=entry.get("security_tier", "") or entry.get("tier", ""),
            category=entry.get("category", ""), provider=entry.get("provider", ""),
            locations=locations, used_by=entry.get("used_by", []),
            description=entry.get("description", ""), documentation=entry.get("documentation", ""),
            note=entry.get("note", ""), status=entry.get("status", "active"), extra=extra,
        )

    def filter(self, category: str = None, tier: str = None, status: str = None) -> List[Credential]:
        result = self.credentials
        if category:
            result = [c for c in result if c.category == category]
        if tier:
            result = [c for c in result if c.security_tier == tier]
        if status:
            result = [c for c in result if c.status == status]
        return result

    def get(self, cred_id: str) -> Optional[Credential]:
        return next((c for c in self.credentials if c.id == cred_id), None)

    def search(self, query: str) -> List[Credential]:
        q = query.lower()
        results = []
        for c in self.credentials:
            searchable = " ".join([
                c.id, c.name, c.type, c.category, c.provider, c.description, c.note,
                " ".join(c.used_by), " ".join(loc.var_name for loc in c.locations),
            ]).lower()
            if q in searchable:
                results.append(c)
        return results

    def did_you_mean(self, cred_id: str, n: int = 3) -> List[str]:
        return difflib.get_close_matches(cred_id, [c.id for c in self.credentials], n=n, cutoff=0.4)
