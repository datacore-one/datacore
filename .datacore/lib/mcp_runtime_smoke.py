#!/usr/bin/env python3
"""Exercise installed MCP Python helpers against disposable task-ledger data."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile

LIBRARY = Path(__file__).resolve().parent
sys.path.insert(0, str(LIBRARY))
import taskledger  # noqa: E402


def verify() -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix='datacore-mcp-runtime-') as directory:
        root = Path(directory).resolve()
        space = root / 'nested/personal'
        (space / '.datacore').mkdir(parents=True)
        marker = space / '.datacore/config.yaml'
        marker.write_text('space: {name: self, type: personal}\n')
        (space / taskledger.MARKER).write_text('taskledger\n')
        ledger = taskledger.Ledger(space, 'fixture@runtime')
        ledger.add('Synthetic retained task')
        ledger.add('Synthetic second task')
        path = ledger.path

        def invoke(helper: str, *, returncode: int = 0) -> dict:
            result = subprocess.run([sys.executable, '-I', str(LIBRARY / helper),
                                     '--root', str(root)], capture_output=True, text=True, timeout=15)
            assert result.returncode == returncode, 'installed helper failed'
            return json.loads(result.stdout)

        catalog = invoke('space_catalog.py')
        assert catalog == {'version': 1, 'spaces': [
            {'path': 'nested/personal', 'name': 'self', 'type': 'personal', 'marked': True}]}
        first = invoke('ledger_health.py')
        assert first['ok'] is True and first['spaces_verified'] == 1
        # Each observation is a fresh interpreter reading the durable result.
        assert invoke('ledger_health.py') == first
        original = path.read_bytes()
        path.write_bytes(original.replace(b'Synthetic retained', b'Corrupted retained'))
        corrupt = invoke('ledger_health.py')
        assert corrupt['ok'] is False and corrupt['spaces_broken'] == 1
        assert 'Corrupted' not in json.dumps(corrupt)
        path.write_bytes(original)
        assert invoke('ledger_health.py')['ok'] is True
        marker.write_text('space: [invalid]\n')
        assert invoke('space_catalog.py', returncode=1) == {
            'version': 1, 'error': 'discovery-unverified'}
    return {name: 'PASS' for name in ('canonical_discovery', 'task_ledger',
            'fresh_process_retrieval', 'tampered_data', 'preserved_recovery', 'invalid_identity_refusal')}


if __name__ == '__main__':
    print(json.dumps(verify(), sort_keys=True))
