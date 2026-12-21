"""Unit tests for v3.0 install_doctor behavior (taskledger dir + manifest.local.yaml)."""
from __future__ import annotations

import install_doctor as D


def test_check_ledger_accepts_v3_ledger_dir(tmp_path):
    root = tmp_path / "Data"
    sp = root / "0-personal"
    (sp / "ledger").mkdir(parents=True)
    (sp / ".datacore").mkdir(parents=True)
    (sp / ".datacore" / "config.yaml").write_text("space:\n  name: personal\n  type: personal\n")
    it = D.check_ledger(root)
    assert it["ok"] is True, it


def test_check_ledger_still_accepts_legacy_events_dir(tmp_path):
    root = tmp_path / "Data"
    sp = root / "0-personal"
    (sp / ".datacore" / "events").mkdir(parents=True)
    it = D.check_ledger(root)
    assert it["ok"] is True, it


def test_check_jobs_prefers_empty_local_manifest_on_fresh_install(tmp_path):
    root = tmp_path / "Data"
    jobs_dir = root / ".datacore" / "lib" / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "manifest.yaml").write_text(
        "version: 1\njobs:\n  - name: fleet-job\n    machine: box\n    schedule: '0 * * * *'\n    cmd: true\n"
    )
    (jobs_dir / "manifest.local.yaml").write_text("version: 1\njobs: []\n")
    it = D.check_jobs(root)
    assert it["ok"] is True, it
    assert "0 job(s)" in it["detail"]


def test_check_jobs_flags_tracked_fleet_manifest_without_local_override(tmp_path):
    root = tmp_path / "Data"
    jobs_dir = root / ".datacore" / "lib" / "jobs"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "manifest.yaml").write_text(
        "version: 1\njobs:\n  - name: fleet-job\n    machine: box\n    schedule: '0 * * * *'\n    cmd: true\n"
    )
    it = D.check_jobs(root)
    assert it["ok"] is False, it
    assert "box" in it["detail"]


def test_check_jobs_overlays_tracked_when_roster_matches_fleet(tmp_path):
    root = tmp_path / "Data"
    jobs_dir = root / ".datacore" / "lib" / "jobs"
    jobs_dir.mkdir(parents=True)
    reg = root / ".datacore" / "registry"
    reg.mkdir(parents=True)
    (reg / "infrastructure.yaml").write_text("servers:\n  box:\n    ssh_alias: box\n")
    (jobs_dir / "manifest.yaml").write_text(
        "version: 1\njobs:\n"
        "  - name: fleet-job\n    machine: box\n    schedule: '0 * * * *'\n    cmd: true\n"
        "  - name: undeclared-job\n    machine: ghost\n    schedule: '0 * * * *'\n    cmd: true\n"
    )
    (jobs_dir / "manifest.local.yaml").write_text("version: 1\njobs: []\n")
    it = D.check_jobs(root)
    assert it["ok"] is False, it
    assert "ghost" in it["detail"]
