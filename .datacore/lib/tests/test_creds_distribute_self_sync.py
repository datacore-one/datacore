"""distribute.sh leaves a self-syncing host alone and still audits it (2026-12-14).

dayshift keeps its own clone of the central secrets store at
~/Data/.datacore/secrets and assembles its env from it with sync.sh. Its
manifest had no ssh target, so every run reported "✗ dayshift: no ssh_alias or
host declared — cannot deliver, will go stale" and failed. Adding a target was
worse: the delivery copies a scoped credential-index.yaml over the file that the
clone tracks in git, the clone goes dirty, and the host's next ff-only pull
fails. That is the same failure as 2026-10-01, when a copied file broke the
overnight preflight. Because dayshift was never audited, a token added on the
Mac and never pushed to central stayed off dayshift with no warning.

A manifest that says `self_sync: true`:
  - is never written to: no env, no index, no broker files, no retire step;
  - is not a failure when it declares no target;
  - is still audited (drift check plus cross-machine fingerprints) when it
    declares one, so a stale self-syncing host fails the run by name.

DONE_WHEN: these tests pass against the real distribute.sh, and a dry run of
the real store reports dayshift as self-syncing, with no "✗ dayshift" line.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _creds_fleet_harness import Fleet  # noqa: E402

INDEX = "credentials:\n- id: fixture-api-key\n  var_name: FIXTURE_API_KEY\n  scope: global\n"
TRACKED_INDEX = "# the copy this host's own clone of central tracks\n"


def _fleet(tmp_path, manifest: str, own_value: str | None = None):
    f = Fleet(tmp_path)
    (f.secrets / "instances" / "hostb.yaml").write_text(manifest)
    f.central({"FIXTURE_API_KEY": "fixture-v1"})
    (f.secrets / "credential-index.yaml").write_text(INDEX)
    # hostb runs its own checkout: the broker is there by git, and so is the
    # index its clone of the central store tracks.
    hl = f.host_file("hostb", "Data/.datacore/lib")
    for p in (f.root / ".datacore" / "lib").iterdir():
        shutil.copy2(p, hl / p.name)
    idx = f.host_file("hostb", "Data/.datacore/secrets/credential-index.yaml")
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text(TRACKED_INDEX)
    if own_value is not None:
        f.write_store("hostb", "Data/.datacore/env/.env", {"FIXTURE_API_KEY": own_value})
    return f


def test_a_self_sync_host_without_a_target_is_not_a_failure(tmp_path):
    f = _fleet(tmp_path, "self_sync: true\nspaces: []\n")
    out = f.distribute()
    assert "✗ hostb" not in out.stdout, out.stdout[-1500:]
    assert "hostb: self_sync" in out.stdout, out.stdout[-1500:]
    assert "✓ hosta -> hosta" in out.stdout, out.stdout[-1500:]


def test_a_self_sync_host_is_never_written_to(tmp_path):
    f = _fleet(tmp_path, "ssh_alias: hostb\nself_sync: true\nspaces: []\n",
               own_value="fixture-v1")
    env = f.host_file("hostb", "Data/.datacore/env/.env")
    before = env.read_text()
    out = f.distribute()
    assert env.read_text() == before, out.stdout[-1500:]
    idx = f.host_file("hostb", "Data/.datacore/secrets/credential-index.yaml")
    assert idx.read_text() == TRACKED_INDEX, (
        "the delivery overwrote the index the host's clone tracks:\n" + out.stdout[-1500:])
    log = f.ssh_log()
    assert "hostb: " not in log.replace("hostb: cd ~/Data 2>/dev/null && timeout 60", ""), (
        "something other than the read-only audit ran on the self-syncing host:\n" + log)


def test_a_self_sync_host_with_a_target_is_still_audited(tmp_path):
    f = _fleet(tmp_path, "ssh_alias: hostb\nself_sync: true\nspaces: []\n",
               own_value="fixture-v1")
    out = f.distribute()
    assert "hostb: no divergence" in out.stdout, out.stdout[-1500:]
    assert out.returncode == 0, out.stdout[-1500:] + out.stderr[-500:]


def test_a_stale_self_sync_host_fails_the_run_by_name(tmp_path):
    f = _fleet(tmp_path, "ssh_alias: hostb\nself_sync: true\nspaces: []\n",
               own_value="fixture-v0-stale")
    out = f.distribute()
    assert out.returncode != 0 and "FIXTURE_API_KEY" in out.stdout, (
        "a self-syncing host holding a stale value went unreported:\n" + out.stdout[-1500:])
