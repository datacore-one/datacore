"""Contract tests for a volume several agents share (`sharedVolumes`).

Every agent has its own home and nothing else. Agents that work on the same files
(a team's workspace, its ledger) name a shared volume and where to mount it. The
volume is a claim in the team namespace like a home is: never a host path, and an
uninstall leaves it in place.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from test_chart import CHART, RUNTIMES, _containers, agent_deployments, of_kind

SHARED = Path(__file__).resolve().parent / "fixtures" / "values-shared.yaml"


def _render(*extra: str) -> list[dict]:
    out = subprocess.run(["helm", "template", "fleet", str(CHART), "-f", str(RUNTIMES), "-f", str(SHARED), *extra],
                         check=True, capture_output=True, text=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def _deployments(docs):
    return {d["metadata"]["name"]: d for d in agent_deployments(docs)}


def test_a_shared_volume_is_a_kept_claim_in_the_team_namespace():
    claims = {d["metadata"]["name"]: d for d in of_kind(_render(), "PersistentVolumeClaim")}
    pvc = claims["shared-workspace"]
    assert pvc["metadata"]["namespace"] == "firm"
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert pvc["spec"]["resources"]["requests"]["storage"] == "2Gi"
    # The homes are untouched: one each, as before.
    assert {"tris-home", "data-home"} <= set(claims)


def test_every_container_of_an_agent_that_names_it_mounts_it():
    deps = _deployments(_render())
    for agent, read_only in (("tris", False), ("data", True)):
        spec = deps[agent]["spec"]["template"]["spec"]
        vols = {v["name"]: v for v in spec["volumes"]}
        containers = _containers(deps[agent])
        assert {"gateway", "cron"} <= set(containers)
        for name, c in containers.items():
            m = [x for x in c["volumeMounts"] if x["mountPath"] == "/srv/workspace"]
            assert len(m) == 1, (agent, name)
            assert bool(m[0].get("readOnly")) is read_only, (agent, name)
            vol = vols[m[0]["name"]]
            assert vol["persistentVolumeClaim"]["claimName"] == "shared-workspace"
            assert "hostPath" not in vol


def test_one_folder_of_a_shared_volume_can_be_mounted_at_its_own_path():
    data = _deployments(_render())["data"]
    vols = {v["name"]: v for v in data["spec"]["template"]["spec"]["volumes"]}
    for name, c in _containers(data).items():
        m = [x for x in c["volumeMounts"] if x["mountPath"] == "/opt/lib"]
        assert len(m) == 1 and m[0]["subPath"] == "lib" and m[0]["readOnly"] is True, name
        assert vols[m[0]["name"]]["persistentVolumeClaim"]["claimName"] == "shared-workspace"
        whole = [x for x in c["volumeMounts"] if x["mountPath"] == "/srv/workspace"]
        assert "subPath" not in whole[0], name


def test_a_pod_names_each_shared_volume_once_however_many_folders_it_mounts():
    # Kubernetes mounts a claim once per pod: the same claim listed as two pod
    # volumes leaves the pod waiting for ever (observed during pod bring-up).
    for dep in _deployments(_render()).values():
        claims = [v["persistentVolumeClaim"]["claimName"] for v in dep["spec"]["template"]["spec"]["volumes"]
                  if "persistentVolumeClaim" in v]
        assert len(claims) == len(set(claims)), claims


def test_standby_mounts_the_shared_volume_too():
    deps = _deployments(_render("--set", "agents.tris.mode=standby"))
    standby = _containers(deps["tris"])["standby"]
    assert [x for x in standby["volumeMounts"] if x["mountPath"] == "/srv/workspace"]


def test_an_agent_that_names_no_shared_volume_gets_none():
    docs = _render("--set", "agents.data.shared=null")
    spec = _deployments(docs)["data"]["spec"]["template"]["spec"]
    assert all("shared" not in v["name"] for v in spec["volumes"])
    for c in spec["containers"]:
        assert all(x["mountPath"] != "/srv/workspace" for x in c["volumeMounts"])


def test_no_shared_volumes_by_default():
    out = subprocess.run(["helm", "template", "fleet", str(CHART), "-f", str(RUNTIMES)],
                         check=True, capture_output=True, text=True).stdout
    claims = [d["metadata"]["name"] for d in yaml.safe_load_all(out) if d and d["kind"] == "PersistentVolumeClaim"]
    assert sorted(claims) == ["data-home", "tris-home"]


def test_naming_a_volume_that_is_not_declared_is_refused():
    r = subprocess.run(["helm", "template", "fleet", str(CHART), "-f", str(RUNTIMES), "-f", str(SHARED),
                        "--set", "agents.tris.shared[0].volume=nowhere", "--set", "agents.tris.shared[0].path=/srv/x"],
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert "agent tris" in r.stderr and "nowhere" in r.stderr and "sharedVolumes" in r.stderr


@pytest.mark.parametrize("path", ["/var/lib/agent/x", "/tmp", "relative/path"])
def test_a_shared_volume_never_lands_inside_the_home_or_tmp(path):
    # Mounted over the agent's own files it would hide them from the backup and the agent.
    r = subprocess.run(["helm", "template", "fleet", str(CHART), "-f", str(RUNTIMES), "-f", str(SHARED),
                        "--set", f"agents.data.shared[0].path={path}", "--set", "agents.data.shared[0].volume=workspace"],
                       capture_output=True, text=True)
    assert r.returncode != 0 and "agent data" in r.stderr
