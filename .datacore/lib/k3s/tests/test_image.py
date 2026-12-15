"""Contract tests for the agent images.

Three layers: agent-base (OS, system Python, supercronic, the agent user, the
role lock and the start guard) and one image per runtime on top of it
(agent-hermes, agent-openclaw), each bringing its own Node.

The agent's duties run on the image's system Python with the agent's own user
site from its volume. On the old host part of that environment came from
Ubuntu's python3-* packages: pytest imports pygments from there, and without it
every promise eval failed (0 green, found on the first live pod).
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

IMAGES = Path(__file__).resolve().parents[1] / "images"
BASE, HERMES, OPENCLAW = IMAGES / "agent-base", IMAGES / "agent-hermes", IMAGES / "agent-openclaw"


def test_system_python_has_the_libraries_the_old_host_had():
    dockerfile = (BASE / "Dockerfile").read_text()
    for pkg in ("python3-pygments", "python3-packaging", "python3-jinja2",
                "python3-dateutil", "python3-tz", "python3-jsonschema",
                "python3-rich", "python3-cryptography", "python3-icalendar"):
        assert pkg in dockerfile, pkg


def test_runtime_images_build_on_the_base_and_bring_their_own_node():
    for img, node in ((HERMES, "22.22.2"), (OPENCLAW, "24.21.0")):
        df = (img / "Dockerfile").read_text()
        assert "ARG BASE" in df and "FROM ${BASE}" in df, img.name
        assert f"NODE_VERSION={node}" in df, img.name
        assert "sha256sum -c" in df, img.name
    assert "ARG OPENCLAW_VERSION=2026.9.3" in (OPENCLAW / "Dockerfile").read_text()
    assert "openclaw@${OPENCLAW_VERSION}" in (OPENCLAW / "Dockerfile").read_text()
    assert "requirements.lock" in (HERMES / "Dockerfile").read_text()
    assert "nodejs.org" not in (BASE / "Dockerfile").read_text()


def test_role_lock_waits_for_a_pod_that_is_still_stopping():
    # A replacement pod (kill switch resume, pod deleted) starts while the old
    # one has up to 90 s to stop. Waiting for the lock starts it as soon as the
    # old one is gone; a real second replica still gives up with 75.
    run = (BASE / "agent-run").read_text()
    assert "--wait 120" in run and "--conflict-exit-code 75" in run
    assert "--nonblock" not in run


def _prepare(tmp_path, frozen: bool):
    home = tmp_path / "home"
    (home / ".datacore/state").mkdir(parents=True)
    if frozen:
        (home / ".datacore/state/k3s-cutover-frozen").write_text("fresh agent, no other host\n")
    hooks = tmp_path / "prepare.d"
    hooks.mkdir()
    (hooks / "10-mark").write_text('#!/bin/sh\ntouch "$HOME/hook-ran"\n')
    (hooks / "10-mark").chmod(0o755)
    env = dict(os.environ, HOME=str(home), AGENT_PREPARE_D=str(hooks))
    r = subprocess.run(["sh", str(BASE / "agent-prepare")], env=env, capture_output=True, text=True)
    return r, home


def test_prepare_refuses_until_the_agent_runs_nowhere_else(tmp_path):
    r, home = _prepare(tmp_path, frozen=False)
    assert r.returncode != 0 and "refusing to start" in r.stderr
    assert not (home / "hook-ran").exists()


def test_prepare_then_runs_the_runtime_hooks(tmp_path):
    r, home = _prepare(tmp_path, frozen=True)
    assert r.returncode == 0, r.stderr
    assert (home / "hook-ran").exists()


def test_hermes_hook_links_the_runtime_into_the_image():
    hook = (HERMES / "prepare.d" / "50-hermes").read_text()
    assert '"$HOME/.hermes/hermes-agent" /opt/hermes-agent' in hook
    assert '"$HOME/.hermes/node" /opt/node' in hook


def test_standby_prepares_the_runtime_without_the_start_marker(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    hooks = tmp_path / "prepare.d"
    hooks.mkdir()
    (hooks / "10-mark").write_text('#!/bin/sh\ntouch "$HOME/hook-ran"\n')
    (hooks / "10-mark").chmod(0o755)
    env = dict(os.environ, HOME=str(home), AGENT_PREPARE_D=str(hooks), AGENT_STANDBY="1")
    r = subprocess.run(["sh", str(BASE / "agent-prepare")], env=env, capture_output=True, text=True)
    assert r.returncode == 0 and "standby" in r.stdout, r.stderr
    assert (home / "hook-ran").exists()


def test_the_base_carries_the_kill_switch_for_an_agent_that_holds_it():
    # Winston's /fleet_* chat commands run fleetctl inside his pod, with a
    # ServiceAccount that may only scale deployments.
    df = (BASE / "Dockerfile").read_text()
    assert "COPY bin/fleetctl /usr/local/bin/fleetctl" in df
    assert "ARG KUBECTL_VERSION=v1.31.4" in df and "dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" in df
    assert "${KUBECTL_SHA256}  /usr/local/bin/kubectl\" | sha256sum -c" in df


def test_hermes_carries_claude_code_for_a_chief_of_staff():
    # Winston's jobs (briefing, morning run, health digest) call `claude -p`;
    # pinned to the version his host ran when he moved (2026-10-25).
    assert "@anthropic-ai/claude-code@2.1.226" in (HERMES / "Dockerfile").read_text()


def test_hermes_listens_to_mattermost_through_the_proxy():
    # Hermes 0.19.0's Mattermost listener opens its connection without looking at
    # the proxy settings, and a pod has no other way out. The image makes it read
    # them, keeps the websocket an http:// request (a proxy forwards that, not
    # ws://), and the build fails if the lines it changes are no longer there.
    df = (HERMES / "Dockerfile").read_text()
    assert "plugins/platforms/mattermost/adapter.py" in df
    assert "ClientSession(trust_env=True," in df
    assert df.count("grep -q") >= 2 and "/api/v4/websocket" in df


def test_every_playbook_command_is_executable():
    # Found by the portable proof on a second machine: `bin/node-setup ...`, the
    # playbook's first command, failed with "command not found" (mode 644).
    import stat
    for p in (IMAGES.parent / "bin").iterdir():
        if p.suffix == ".sh":
            continue  # sourced, not run
        assert p.stat().st_mode & stat.S_IXUSR, f"{p.name} is not executable"


def test_base_pip_install_ignores_apt_installed_packages():
    # Ubuntu's python3-cryptography (pulled in by python3-openssl) ships without
    # a pip RECORD file; pip must ignore apt-installed distributions so pinning
    # cryptography==50.0.2 succeeds on a clean build from scratch.
    df = (BASE / "Dockerfile").read_text()
    assert "--break-system-packages --ignore-installed" in df
    assert "cryptography==50.0.2" in df


def test_hermes_parameterizes_datacore_and_plur_versions():
    df = (HERMES / "Dockerfile").read_text()
    for arg in ("ARG DATACORE_CLI_VERSION=2.7.0",
                "ARG DATACORE_MCP_VERSION=2.3.0",
                "ARG PLUR_VERSION=0.25.1"):
        assert arg in df, arg
    for pkg in ("@datacore-one/cli@${DATACORE_CLI_VERSION}",
                "@datacore-one/mcp@${DATACORE_MCP_VERSION}",
                "@plur-ai/cli@${PLUR_VERSION}",
                "@plur-ai/mcp@${PLUR_VERSION}"):
        assert pkg in df, pkg


def test_agent_run_uses_tini_for_pid1_and_no_fork_lock():
    run = (BASE / "agent-run").read_text()
    assert "/usr/bin/tini" in run
    assert '"$tini" -g -- flock --no-fork --wait 120 --conflict-exit-code 75' in run


def _wait_for_lock(lock: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if lock.exists():
            probe = subprocess.run(
                ["flock", "--nonblock", "--conflict-exit-code", "75", str(lock), "true"],
                capture_output=True,
            )
            if probe.returncode == 75:
                return
        time.sleep(0.05)
    raise AssertionError(f"lock {lock} was not acquired within {timeout}s")


def test_agent_run_stops_sleeping_child_promptly_on_sigterm(tmp_path):
    # Sending SIGTERM to agent-run must stop a sleeping child in under 2 s
    # and release the role lock immediately (no 90 s pod termination stall).
    home = tmp_path / "home"
    home.mkdir()
    lock = home / ".datacore" / "state" / "k3s-gateway.lock"
    env = dict(os.environ, HOME=str(home))
    proc = subprocess.Popen(
        ["sh", str(BASE / "agent-run"), "gateway", "sleep", "30"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        _wait_for_lock(lock)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"agent-run took {elapsed:.2f}s to stop on SIGTERM"
        probe = subprocess.run(
            ["flock", "--nonblock", "--conflict-exit-code", "75", str(lock), "true"],
            capture_output=True,
        )
        assert probe.returncode == 0, "sleeping child still holds the role lock after SIGTERM"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_agent_run_pid1_delegates_to_tini_and_stops_on_sigterm(tmp_path):
    # When running as PID 1 (as Kubernetes `command:` does), agent-run must exec
    # tini -g so PID 1 catches SIGTERM and forwards it to the child process group.
    if not shutil.which("unshare"):
        return
    check = subprocess.run(
        ["unshare", "--user", "--pid", "--fork", "--", "sh", "-c", "echo $$"],
        capture_output=True, text=True,
    )
    if check.returncode != 0 or check.stdout.strip() != "1":
        return

    home = tmp_path / "home"
    home.mkdir()
    args_log = tmp_path / "tini-args.txt"
    fake_tini = tmp_path / "fake-tini"
    fake_tini.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, subprocess, sys\n"
        f"open({str(args_log)!r}, 'w').write(' '.join(sys.argv[1:]) + '\\n')\n"
        "idx = sys.argv.index('--')\n"
        "cmd = sys.argv[idx + 1:]\n"
        "child = subprocess.Popen(cmd, start_new_session=True)\n"
        "def fwd(sig, _frame):\n"
        "    try:\n"
        "        os.killpg(child.pid, sig)\n"
        "    except ProcessLookupError:\n"
        "        pass\n"
        "signal.signal(signal.SIGTERM, fwd)\n"
        "signal.signal(signal.SIGINT, fwd)\n"
        "sys.exit(child.wait())\n"
    )
    fake_tini.chmod(0o755)

    lock = home / ".datacore" / "state" / "k3s-gateway.lock"
    env = dict(os.environ, HOME=str(home), AGENT_RUN_TINI=str(fake_tini))
    proc = subprocess.Popen(
        ["unshare", "--user", "--pid", "--fork", "--",
         "sh", str(BASE / "agent-run"), "gateway", "sleep", "30"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        _wait_for_lock(lock)
        assert args_log.read_text().startswith("-g -- flock --no-fork --wait 120 --conflict-exit-code 75 ")
        children_file = Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
        pid1_outer = int(children_file.read_text().strip().split()[0])
        t0 = time.monotonic()
        os.kill(pid1_outer, signal.SIGTERM)
        proc.wait(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"PID 1 agent-run took {elapsed:.2f}s to stop on SIGTERM"
        probe = subprocess.run(
            ["flock", "--nonblock", "--conflict-exit-code", "75", str(lock), "true"],
            capture_output=True,
        )
        assert probe.returncode == 0, "child still holds lock after PID 1 SIGTERM"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
