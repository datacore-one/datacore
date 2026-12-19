"""DAY-6: Anything fixed overnight is listed as repaired. A check that couldn't
run says "could not tell", never "all clear".

Kind: deterministic. The real 3.0 `job_report` collectors and `recheck` (the
03:30 step that writes the repairs fragment the briefing reads), on tmp
state/fragment dirs; only the host `systemctl` command is faked.

Seeded failure (AM-15/17): a unit that failed at 02:00 and passes at 03:30
(must be "repaired"); a v2 check that failed at 02:00 whose log cannot be read
at 03:30 (must NOT be "repaired": nobody could tell); systemctl that cannot
run on the host (must be a finding, not an empty list).
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import job_report as JR


@pytest.fixture
def host(tmp_path):
    (tmp_path / "state").mkdir()
    return tmp_path


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _swept(host: Path, findings: list[dict]) -> None:
    (host / "state" / f"{_today()}.json").write_text(json.dumps({"findings": findings}))


def _fragment(host: Path) -> dict:
    return json.loads((host / "frag" / _today() / "repairs.json").read_text())


def _systemctl(ok: bool):
    def run(cmd, **kwargs):
        if ok:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 127, "", "systemctl: command not found")
    return run


def test_what_was_fixed_overnight_is_listed_as_repaired(host):
    (host / "v2.log").write_text("  ok  VERSION 2.0.0\n")
    _swept(host, [{"id": "unit:x.service", "kind": "unit", "unit": "x.service",
                   "title": "unit x.service failed", "tried": "re-ran x.service (rc 0)"}])
    JR.recheck(
        state_dir=host / "state",
        fragments_dir=host / "frag",
        findings_fn=lambda: JR.collect_failed_units(run_cmd=_systemctl(ok=True)) + JR.collect_v2_log(host / "v2.log"),
        day=_today(),
    )
    frag = _fragment(host)
    assert [r["title"] for r in frag["repaired"]] == ["unit x.service failed"]
    assert frag["still_failing"] == []


def test_a_check_that_could_not_run_never_counts_as_repaired(host):
    # no v2.log at 03:30: the check could not run
    _swept(host, [{"id": "v2-egress-declared", "kind": "v2", "title": "v2-verify: egress declared",
                   "item": "repair-v2-egress-declared"}])
    JR.recheck(
        state_dir=host / "state",
        fragments_dir=host / "frag",
        findings_fn=lambda: JR.collect_failed_units(run_cmd=_systemctl(ok=True)) + JR.collect_v2_log(host / "v2.log"),
        day=_today(),
    )
    frag = _fragment(host)
    repaired = [r["title"] for r in frag["repaired"]]
    assert "v2-verify: egress declared" not in repaired, (
        "the 03:30 check could not read its log, and the 02:00 failure was reported as repaired")
    text = json.dumps(frag).lower()
    assert "could not tell" in text or "egress declared" in json.dumps(frag["still_failing"]).lower()


def test_a_host_check_that_cannot_run_is_a_finding_not_all_clear():
    found = JR.collect_failed_units(run_cmd=_systemctl(ok=False))
    assert found, "systemctl could not run and the unit check reported nothing (all clear)"
    assert any("could not" in (f.get("title", "") + f.get("evidence", "")).lower() for f in found)
