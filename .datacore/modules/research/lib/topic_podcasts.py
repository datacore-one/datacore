#!/usr/bin/env python3
"""Fill topic notebooks in Gemini Notebook from a JSON file and queue one audio overview each.

    python3 topic_podcasts.py TOPICS.json [--format deep-dive|brief] [--length short|default|long]

TOPICS.json: {"topics": [{"title", "notebook" (id or null = create), "instructions", "sources": [url, ...]}]}

Writes the notebook id back into TOPICS.json when it creates one, so a rerun adds to the same
notebook instead of forking a new one. Prints one line per topic with the notebook link and
whether the audio was queued. Listening happens in the NotebookLM app; nothing is downloaded.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def client() -> str:
    for c in (os.environ.get('NOTEBOOKLM_BIN'), shutil.which('notebooklm'),
              str(Path.home() / '.local/share/notebooklm-venv/bin/notebooklm')):
        if c and Path(c).exists():
            return c
    sys.exit("no notebooklm client found (see research module CLAUDE.md, 'Gemini Notebook CLI')")


def run(argv, timeout=180):
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or '') + (r.stderr or '')


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('topics')
    ap.add_argument('--format', default='deep-dive')
    ap.add_argument('--length', default='default')
    a = ap.parse_args()
    nb = client()
    path = Path(a.topics)
    data = json.loads(path.read_text())

    code, out = run([nb, 'auth', 'check', '--test', '--json'], 60)
    if '"status": "ok"' not in out:
        sys.exit("Gemini Notebook sign-in is not working: run `notebooklm login --browser chrome` first")

    failures = 0
    for t in data['topics']:
        if not t.get('notebook'):
            code, out = run([nb, 'create', t['title'], '--json'], 60)
            m = UUID.search(out)
            if code or not m:
                print(f"FAILED  {t['title']}: notebook not created: {' '.join(out.split())[:200]}")
                failures += 1
                continue
            t['notebook'] = m.group(0)
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
        nid = t['notebook']
        added = 0
        for src in t['sources']:
            code, out = run([nb, 'source', 'add', '--notebook', nid, '--timeout', '120', src], 240)
            if code == 0:
                added += 1
            else:
                print(f"  source failed ({t['title']}): {src} :: {' '.join(out.split())[:160]}")
        code, out = run([nb, 'generate', 'audio', '--notebook', nid, '--format', a.format,
                         '--length', a.length, '--retry', '2', t['instructions']], 180)
        status = 'audio queued' if code == 0 else f"AUDIO FAILED: {' '.join(out.split())[:200]}"
        failures += code != 0
        print(f"{t['title']}: {added}/{len(t['sources'])} sources added, {status}\n"
              f"  https://notebooklm.google.com/notebook/{nid}")
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
