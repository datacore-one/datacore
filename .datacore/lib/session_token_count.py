#!/usr/bin/env python3
"""
session_token_count.py — count tokens for a Claude Code session by reading
its transcript JSONL and summing the usage objects. No estimation; the API
returns exact counts per turn.

Usage:
  # Most recent session (default — what /wrap-up wants)
  python3 .datacore/lib/session_token_count.py

  # Specific session
  python3 .datacore/lib/session_token_count.py --session <uuid>

  # All sessions today
  python3 .datacore/lib/session_token_count.py --today

  # Pretty JSON for embedding in /wrap-up output
  python3 .datacore/lib/session_token_count.py --json
"""
from __future__ import annotations
import argparse
import json
import os
import sys
from dataclasses import dataclass, field, asdict
from glob import glob
from pathlib import Path
from datetime import datetime


PROJECTS_DIR = Path.home() / '.claude' / 'projects'


@dataclass
class TokenTotals:
    input_tokens:               int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens:    int = 0
    output_tokens:              int = 0
    turns:                      int = 0
    web_search_requests:        int = 0
    web_fetch_requests:         int = 0

    @property
    def total_uncached(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def total_input_processed(self) -> int:
        """All input tokens including cache hits — what the API actually saw."""
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens

    @property
    def total_billable(self) -> int:
        """Approximate billable: cache reads are 10% cost, cache writes 125%; rough sum."""
        return (
            self.input_tokens
            + int(self.cache_creation_input_tokens * 1.25)
            + int(self.cache_read_input_tokens * 0.10)
            + self.output_tokens
        )


def add_usage(totals: TokenTotals, usage: dict) -> None:
    totals.input_tokens               += usage.get('input_tokens', 0) or 0
    totals.cache_creation_input_tokens += usage.get('cache_creation_input_tokens', 0) or 0
    totals.cache_read_input_tokens    += usage.get('cache_read_input_tokens', 0) or 0
    totals.output_tokens              += usage.get('output_tokens', 0) or 0
    server_tool = usage.get('server_tool_use') or {}
    totals.web_search_requests += server_tool.get('web_search_requests', 0) or 0
    totals.web_fetch_requests  += server_tool.get('web_fetch_requests', 0) or 0


def find_usages(node, found: list) -> None:
    """Walk an arbitrary JSON value and collect every dict named 'usage'."""
    if isinstance(node, dict):
        if 'usage' in node and isinstance(node['usage'], dict):
            found.append(node['usage'])
        for v in node.values():
            find_usages(v, found)
    elif isinstance(node, list):
        for item in node:
            find_usages(item, found)


def count_session(transcript_path: Path) -> TokenTotals:
    totals = TokenTotals()
    with transcript_path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            usages: list = []
            find_usages(rec, usages)
            for u in usages:
                add_usage(totals, u)
                totals.turns += 1
    return totals


def current_project_transcripts() -> list[Path]:
    """Return .jsonl files for the current working directory's Claude project."""
    encoded = str(Path.cwd()).replace('/', '-')
    proj_dir = PROJECTS_DIR / encoded
    if proj_dir.exists():
        return list(proj_dir.glob('*.jsonl'))
    return []


def latest_transcript() -> Path | None:
    """Return the most recently modified .jsonl, preferring the current project.

    Narrows to the current project directory first so concurrent sessions in
    other projects do not shadow the calling session via mtime comparison.
    Falls back to all projects only when no current-project transcript exists.
    """
    candidates = current_project_transcripts()
    if not candidates:
        candidates = list(PROJECTS_DIR.glob('*/*.jsonl'))
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def all_today() -> list[Path]:
    today = datetime.now().date()
    out = []
    for p in PROJECTS_DIR.glob('*/*.jsonl'):
        if datetime.fromtimestamp(p.stat().st_mtime).date() == today:
            out.append(p)
    return sorted(out, key=lambda p: p.stat().st_mtime)


def fmt_int(n: int) -> str:
    return f'{n:,}'


def _price_for(model: str) -> tuple[float, float]:
    """(input, output) USD per 1M tokens, from agent_task_cost_model.PRICES."""
    try:
        from agent_task_cost_model import PRICES
    except ImportError:
        PRICES = {'opus': (5.0, 25.0), 'sonnet': (3.0, 15.0), 'haiku': (1.0, 5.0), 'fable': (10.0, 50.0)}
    m = (model or '').lower()
    for family in ('fable', 'opus', 'sonnet', 'haiku'):
        if family in m:
            for key, val in PRICES.items():
                if key.startswith(family):
                    return val
    return (0.0, 0.0)  # <synthetic> and unknown models carry no cost


def usage_breakdown(days: float, group: str = 'project') -> dict:
    """Usage over the last `days`, grouped by project / day / hour / model.

    Unlike count_session(), this de-duplicates on (message.id, requestId) —
    Claude Code writes one JSONL line per content block, each repeating the
    same usage — and includes subagent transcripts (<session>/subagents/).
    Cost is API-list-price equivalent: a proxy for plan-limit consumption.
    """
    from datetime import timedelta, timezone
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff_ts = cutoff.timestamp()
    seen: set = set()
    groups: dict = {}
    labels: dict = {}       # sessionId -> first human prompt (group='session')
    first_seen: dict = {}   # sessionId -> (first timestamp, project)
    for p in PROJECTS_DIR.rglob('*.jsonl'):
        try:
            if p.stat().st_mtime < cutoff_ts:
                continue
        except OSError:
            continue
        project = p.relative_to(PROJECTS_DIR).parts[0]
        try:
            fh = p.open()
        except OSError:
            continue
        with fh:
            for line in fh:
                if group == 'session' and '"usage"' not in line:
                    if '"type":"user"' in line or '"type": "user"' in line:
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        sid = rec.get('sessionId')
                        if sid and sid not in labels and not rec.get('isSidechain'):
                            content = (rec.get('message') or {}).get('content')
                            if isinstance(content, list):
                                content = ' '.join(c.get('text', '') for c in content
                                                   if isinstance(c, dict) and c.get('type') == 'text')
                            if isinstance(content, str) and content.strip() \
                                    and not content.lstrip().startswith('<'):
                                labels[sid] = ' '.join(content.split())[:70]
                    continue
                if '"usage"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg = rec.get('message') or {}
                usage = msg.get('usage')
                ts = rec.get('timestamp')
                if not isinstance(usage, dict) or not ts:
                    continue
                key = (msg.get('id'), rec.get('requestId'))
                if key != (None, None):
                    if key in seen:
                        continue
                    seen.add(key)
                try:
                    when = datetime.fromisoformat(ts.replace('Z', '+00:00'))
                except ValueError:
                    continue
                if when < cutoff:
                    continue
                model = msg.get('model') or '?'
                if group == 'day':
                    g = when.strftime('%Y-%m-%d')
                elif group == 'hour':
                    g = when.strftime('%Y-%m-%d %H:00Z')
                elif group == 'model':
                    g = model
                elif group == 'session':
                    g = rec.get('sessionId') or p.stem
                    first_seen.setdefault(g, (when, project))
                else:
                    g = project
                row = groups.setdefault(g, {'calls': 0, 'input': 0, 'output': 0,
                                            'cache_write': 0, 'cache_read': 0,
                                            'usd_equiv': 0.0, 'sessions': set()})
                inp = usage.get('input_tokens', 0) or 0
                out = usage.get('output_tokens', 0) or 0
                cw = usage.get('cache_creation_input_tokens', 0) or 0
                cr = usage.get('cache_read_input_tokens', 0) or 0
                pin, pout = _price_for(model)
                row['calls'] += 1
                row['input'] += inp
                row['output'] += out
                row['cache_write'] += cw
                row['cache_read'] += cr
                row['usd_equiv'] += (inp * pin + cw * pin * 1.25 + cr * pin * 0.10 + out * pout) / 1e6
                row['sessions'].add(rec.get('sessionId'))
    for row in groups.values():
        row['sessions'] = len(row['sessions'])
    if group == 'session':
        relabelled = {}
        for sid, row in groups.items():
            when, project = first_seen.get(sid, (None, ''))
            stamp = when.strftime('%m-%d %H:%M') if when else '?'
            relabelled[f'{stamp} {project[-18:]} | {labels.get(sid, sid[:8])}'] = row
        groups = relabelled
    return groups


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session', help='Session UUID (basename of .jsonl, no extension)')
    parser.add_argument('--today',   action='store_true', help='Sum all sessions modified today')
    parser.add_argument('--json',    action='store_true', help='Output JSON')
    parser.add_argument('--no-cache', action='store_true', help='Hide cache-detail rows')
    parser.add_argument('--breakdown', type=float, metavar='DAYS',
                        help='Usage over the last DAYS across all projects (deduplicated, with subagents)')
    parser.add_argument('--by', choices=['project', 'day', 'hour', 'model', 'session'], default='project',
                        help='Grouping for --breakdown (default: project)')
    args = parser.parse_args()

    if args.breakdown is not None:
        groups = usage_breakdown(args.breakdown, args.by)
        if args.json:
            print(json.dumps(groups, indent=2))
            return 0
        total = sum(r['usd_equiv'] for r in groups.values()) or 1.0
        order = sorted(groups.items(), key=(lambda kv: kv[0]) if args.by in ('day', 'hour')
                       else (lambda kv: -kv[1]['usd_equiv']))
        print(f'{"group":<70} {"$equiv":>9} {"share":>6} {"calls":>7} {"sess":>5} {"output":>12} {"cache_read":>15}')
        for g, r in order:
            print(f'{g[-70:]:<70} {r["usd_equiv"]:>9.2f} {100 * r["usd_equiv"] / total:>5.1f}% '
                  f'{r["calls"]:>7} {r["sessions"]:>5} {r["output"]:>12,} {r["cache_read"]:>15,}')
        print(f'{"TOTAL":<70} {total:>9.2f}')
        return 0

    sessions: list[tuple[str, Path]] = []
    if args.today:
        for p in all_today():
            sessions.append((p.stem, p))
    elif args.session:
        match = list(PROJECTS_DIR.glob(f'*/{args.session}.jsonl'))
        if not match:
            print(f'session not found: {args.session}', file=sys.stderr)
            return 1
        sessions.append((args.session, match[0]))
    else:
        # Prefer CLAUDE_SESSION_ID env var if set (hook context, or
        # explicitly exported by /wrap-up). The "latest by mtime"
        # fallback is wrong when multiple sessions are active in
        # parallel — the most recently touched isn't necessarily the
        # calling session.
        env_id = os.environ.get('CLAUDE_SESSION_ID')
        if env_id:
            match = list(PROJECTS_DIR.glob(f'*/{env_id}.jsonl'))
            if match:
                sessions.append((env_id, match[0]))
            else:
                print(f'CLAUDE_SESSION_ID={env_id} but transcript not found', file=sys.stderr)
                return 1
        else:
            latest = latest_transcript()
            if not latest:
                print('no transcripts found', file=sys.stderr)
                return 1
            sessions.append((latest.stem, latest))

    grand = TokenTotals()
    per_session = []
    for sid, p in sessions:
        tot = count_session(p)
        per_session.append((sid, p, tot))
        grand.input_tokens               += tot.input_tokens
        grand.cache_creation_input_tokens += tot.cache_creation_input_tokens
        grand.cache_read_input_tokens    += tot.cache_read_input_tokens
        grand.output_tokens              += tot.output_tokens
        grand.turns                      += tot.turns
        grand.web_search_requests        += tot.web_search_requests
        grand.web_fetch_requests         += tot.web_fetch_requests

    if args.json:
        out = {
            'sessions': [
                {
                    'session_id':                sid,
                    'transcript_path':           str(p),
                    'size_bytes':                p.stat().st_size,
                    **asdict(tot),
                    'total_input_processed':     tot.total_input_processed,
                    'total_billable_estimate':   tot.total_billable,
                }
                for sid, p, tot in per_session
            ],
            'grand_total': {
                **asdict(grand),
                'total_input_processed':   grand.total_input_processed,
                'total_billable_estimate': grand.total_billable,
            },
        }
        print(json.dumps(out, indent=2, default=str))
        return 0

    # Human-readable
    for sid, p, tot in per_session:
        print(f'session {sid}')
        print(f'  transcript:  {p}')
        print(f'  size:        {p.stat().st_size // 1024} KB')
        print(f'  turns:       {fmt_int(tot.turns)}')
        print(f'  input:       {fmt_int(tot.input_tokens)}')
        if not args.no_cache:
            print(f'  cache write: {fmt_int(tot.cache_creation_input_tokens)}')
            print(f'  cache read:  {fmt_int(tot.cache_read_input_tokens)}')
        print(f'  output:      {fmt_int(tot.output_tokens)}')
        print(f'  TOTAL:       {fmt_int(tot.total_input_processed + tot.output_tokens)}  (input + output, all categories)')
        if tot.web_search_requests + tot.web_fetch_requests:
            print(f'  server tools: search={tot.web_search_requests} fetch={tot.web_fetch_requests}')
        print()

    if len(per_session) > 1:
        print('=== GRAND TOTAL ===')
        print(f'  turns:       {fmt_int(grand.turns)}')
        print(f'  input:       {fmt_int(grand.input_tokens)}')
        if not args.no_cache:
            print(f'  cache write: {fmt_int(grand.cache_creation_input_tokens)}')
            print(f'  cache read:  {fmt_int(grand.cache_read_input_tokens)}')
        print(f'  output:      {fmt_int(grand.output_tokens)}')
        print(f'  TOTAL:       {fmt_int(grand.total_input_processed + grand.output_tokens)}')

    return 0


if __name__ == '__main__':
    sys.exit(main())
