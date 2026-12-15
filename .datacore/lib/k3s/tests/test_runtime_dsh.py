"""Contract tests for the DeepSeek Harness runtime (`runtime: dsh`).

An agent on DeepSeek Harness is one more pod type: it names the runtime and gets the
same pod as every other agent (gateway, schedule, one home volume, the proxy, the role
lock), with the harness's image, command and paths coming from the runtime template.

The harness has no chat gateway of its own, so the gateway container runs a bridge
that reads the chat, admits a message through a gate, runs one harness turn and posts
the answer; the bridge lives in the image at /opt/dsh-agent.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from test_chart import RUNTIMES, CHART, _containers, _env, render_runtimes  # noqa: F401

import yaml

IMAGES = Path(__file__).resolve().parents[1] / "images"
DSH = IMAGES / "agent-dsh"
WORKER = ("--set", "agents.worker.runtime=dsh", "--set", "agents.worker.running=true", "--set", "agents.worker.storage=1Gi",
          "--set", "agents.worker.signingKeySecret=worker-signing-key", "--set", "agents.worker.signingKeyName=worker.key",
          "--set-string", "agents.worker.crontab=*/30 * * * * echo tick")   # every agent has a schedule, as in the fixture


def test_an_agent_on_deepseek_harness_is_one_more_runtime():
    deps = render_runtimes(*WORKER)
    worker, tris = _containers(deps["worker"]), _containers(deps["tris"])
    assert worker["gateway"]["image"].startswith("agent-dsh:")
    assert worker["gateway"]["command"][2:] == ["python3", "/opt/dsh-agent/bridge.py", "run"]
    env = _env(worker["gateway"])
    assert env["DSH_HOME"] == "/var/lib/agent/.dsh" and env["DSH_AGENT_STATE"] == "/var/lib/agent/.dsh-agent"
    assert "HERMES_HOME" not in env and "OPENCLAW_STATE_DIR" not in env
    assert env["PATH"].endswith("/opt/node/bin")
    # Everything else is what every agent gets.
    assert set(worker) == set(tris)
    assert worker["gateway"]["command"][:2] == tris["gateway"]["command"][:2]        # the same role lock
    assert {c["image"] for c in worker.values()} == {worker["gateway"]["image"]}


def test_the_node_scripts_learn_the_dsh_agents_runtime_and_what_not_to_back_up():
    out = subprocess.run(["helm", "template", "fleet", str(CHART), "-f", str(RUNTIMES), *WORKER],
                         check=True, capture_output=True, text=True).stdout
    cms = {d["metadata"]["name"]: d for d in yaml.safe_load_all(out) if d and d["kind"] == "ConfigMap"}
    data = cms["worker-agent"]["data"]
    assert (data["runtime"], data["home"]) == ("dsh", "/var/lib/agent")
    assert data["image"].startswith("agent-dsh:")
    assert data["backupExclude"] == ".dsh/profiles/headless/node_modules"   # reinstalled from the image, not state


def test_the_dsh_image_is_built_like_the_other_runtime_images():
    df = (DSH / "Dockerfile").read_text()
    assert "ARG BASE" in df and "FROM ${BASE}" in df
    assert "NODE_VERSION=24." in df and "sha256sum -c" in df        # the harness needs Node 24.9 or newer
    assert "ARG DSH_VERSION=0.2.2-rc.5" in df and "@deepseek-ai/dsh@${DSH_VERSION}" in df
    for arg in ("ARG DATACORE_CLI_VERSION=2.7.0",
                "ARG DATACORE_MCP_VERSION=2.3.0",
                "ARG PLUR_VERSION=0.25.1"):
        assert arg in df, arg
    for pkg in ("@datacore-one/cli@${DATACORE_CLI_VERSION}",
                "@datacore-one/mcp@${DATACORE_MCP_VERSION}",
                "@plur-ai/cli@${PLUR_VERSION}",
                "@plur-ai/mcp@${PLUR_VERSION}"):
        assert pkg in df, pkg                                         # Datacore and PLUR, as in every runtime image
    assert "USER 1000" in df and "/opt/dsh-agent" in df


def test_the_dsh_hook_prepares_the_harness_profile_in_the_agents_home(tmp_path):
    hook = DSH / "prepare.d" / "50-dsh"
    assert os.access(hook, os.X_OK)
    home, image, bin_ = tmp_path / "home", tmp_path / "dsh-agent", tmp_path / "bin"
    for d in (home, image, bin_):
        d.mkdir()
    (image / "cordis.patch.yml").write_text("- id: agent-default-model\n")
    # The profile built into the image, with PLUR's plugin in its packages.
    template = tmp_path / "template"
    (template / "node_modules" / "@plur-ai" / "dsh").mkdir(parents=True)
    (template / "package.json").write_text('{"dsh": {"profile": {"bundles": ["@plur-ai/dsh"]}}}')
    (template / "cordis.yml").write_text("- id: from-the-image\n")
    # A stand-in for the harness: the first run of a profile creates its folder (and,
    # for real, installs the profile's packages from the network).
    (bin_ / "dsh").write_text('#!/bin/sh\nmkdir -p "$DSH_HOME/profiles/headless"\ntouch "$DSH_HOME/harness-was-run"\n')
    (bin_ / "dsh").chmod(0o755)
    env = dict(os.environ, HOME=str(home), DSH_HOME=str(home / ".dsh"), DSH_AGENT_DIR=str(image),
               DSH_PROFILE_TEMPLATE=str(template), DSH_AGENT_STATE=str(home / ".dsh-agent"),
               PLUR_SCOPE="project:worker", PATH=f"{bin_}:{os.environ['PATH']}")
    r = subprocess.run(["sh", str(hook)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    profile = home / ".dsh" / "profiles" / "headless"
    # The profile comes whole from the image; the harness is not run to create it. Its
    # first run installs packages from the network, and in a pod that hangs.
    assert not (home / ".dsh" / "harness-was-run").exists()
    assert (profile / "cordis.yml").read_text() == "- id: from-the-image\n"
    patch = (profile / "cordis.patch.yml").read_text()
    assert patch.startswith("- id: agent-default-model")                 # the model settings from the image, first
    assert "- id: plur" in patch and "scope: project:worker" in patch and f"path: {home}/.plur" in patch
    assert (profile / "package.json").read_text() == (template / "package.json").read_text()
    # The packages are a real copy under the profile (a link breaks the plugin's loading).
    assert not (profile / "node_modules").is_symlink() and (profile / "node_modules" / "@plur-ai" / "dsh").is_dir()
    assert (home / ".dsh-agent" / "work").is_dir() and (home / ".dsh-agent" / "state").is_dir()
    # Safe to run again; the settings are rewritten, not appended to, and the packages
    # are not copied a second time for the same image version...
    (profile / "node_modules" / "kept").write_text("x")
    assert subprocess.run(["sh", str(hook)], env=env, capture_output=True, text=True).returncode == 0
    assert (profile / "cordis.patch.yml").read_text().count("- id: plur") == 1
    assert (profile / "node_modules" / "kept").exists()
    # The profile's own settings file is the agent's once it exists; a start keeps it.
    (profile / "cordis.yml").write_text("- id: changed-by-the-agent\n")
    subprocess.run(["sh", str(hook)], env=env, check=True, capture_output=True)
    assert (profile / "cordis.yml").read_text() == "- id: changed-by-the-agent\n"
    # ...but are replaced when the image brings another version.
    (template / ".stamp").write_text("dsh 9 plur-dsh 9\n")
    subprocess.run(["sh", str(hook)], env=env, check=True, capture_output=True)
    assert not (profile / "node_modules" / "kept").exists()
    # With no operator-set scope the agent's scope is its own name (a pod's hostname).
    del env["PLUR_SCOPE"]
    subprocess.run(["sh", str(hook)], env=env, check=True, capture_output=True)
    assert "scope: project:" in (profile / "cordis.patch.yml").read_text()
    # An image without the plugin still starts, without memory, and says so.
    env["DSH_PROFILE_TEMPLATE"] = str(tmp_path / "none")
    r = subprocess.run(["sh", str(hook)], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "without PLUR memory" in r.stdout
    assert "- id: plur" not in (profile / "cordis.patch.yml").read_text()


def test_the_image_carries_the_bridge_and_plurs_plugin():
    for part in ("bridge.py", "layer.py", "smallledger.py", "cordis.patch.yml"):
        assert (DSH / "dsh-agent" / part).is_file(), part
    df = (DSH / "Dockerfile").read_text()
    assert "ARG PLUR_DSH_VERSION=0.25.1" in df and "@plur-ai/dsh@${PLUR_DSH_VERSION}" in df
    assert "pnpm@${PNPM_VERSION}" in df and "/usr/local/bin/mm-post" in df
    assert "pnpm-workspace.yaml" in df
    # PLUR 0.25.1 supports DSH 0.2.x natively; the 0.24.0 workarounds must be gone.
    assert "allow-version" not in df
    assert "--accept-risk" not in df
    assert "d['dsh']['profile']['bundles']" not in df
    # The bridge takes its folders from the runtime's folder in the agent's home.
    assert "DSH_AGENT_STATE" in (DSH / "dsh-agent" / "bridge.py").read_text()


def test_the_node_pins_the_dsh_image_like_the_others():
    script = (Path(__file__).resolve().parents[1] / "bin" / "node-setup").read_text()
    assert "agent-(hermes|openclaw|dsh|egress)" in script
