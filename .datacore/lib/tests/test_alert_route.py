"""Unit tests for alert_route.py (decoupled alert delivery without job_verify)."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import alert_route


def test_alert_command_prefers_env_over_file(tmp_path, monkeypatch):
    cfg = tmp_path / "alerts.yaml"
    cfg.write_text("command: echo from-file\n", encoding="utf-8")
    monkeypatch.setenv("DATACORE_ALERTS_FILE", str(cfg))
    monkeypatch.delenv("DATACORE_ALERT_COMMAND", raising=False)
    assert alert_route.alert_command() == "echo from-file"

    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "echo from-env")
    assert alert_route.alert_command() == "echo from-env"


def test_send_command_delivers_stdin_and_handles_failure(tmp_path, monkeypatch):
    out = tmp_path / "received.txt"
    monkeypatch.setenv("DATACORE_ALERT_COMMAND", f"cat > {out}")
    assert alert_route.send_command("sync alert payload") is True
    assert out.read_text(encoding="utf-8") == "sync alert payload"

    monkeypatch.setenv("DATACORE_ALERT_COMMAND", "exit 2")
    assert alert_route.send_command("fails") is False


def test_send_telegram_invokes_sender_script(tmp_path):
    out = tmp_path / "tg.txt"
    sender = tmp_path / "winston_send.py"
    sender.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"Path({str(out)!r}).write_text(' '.join(sys.argv[1:]) + ':' + sys.stdin.read())\n",
        encoding="utf-8",
    )
    assert alert_route.send_telegram("hello", sender=sender) is True
    assert out.read_text(encoding="utf-8") == "--alert:hello"
    assert alert_route.send_telegram("hello", sender=tmp_path / "missing.py") is False


def test_send_telegram_respects_datacore_root(tmp_path, monkeypatch):
    out = tmp_path / "tg-root.txt"
    sender = tmp_path / ".datacore/modules/chief-of-staff/server/lib/winston_send.py"
    sender.parent.mkdir(parents=True)
    sender.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"Path({str(out)!r}).write_text(sys.stdin.read())\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    assert alert_route.send_telegram("via env root") is True
    assert out.read_text(encoding="utf-8") == "via env root"


def test_send_telegram_prefers_v3_cos_send_alert(tmp_path, monkeypatch):
    out = tmp_path / "cos-alert.txt"
    cos_dir = tmp_path / ".datacore/modules/chief-of-staff/cos"
    cos_dir.mkdir(parents=True)
    (cos_dir / "__init__.py").write_text("", encoding="utf-8")
    (cos_dir / "send.py").write_text("", encoding="utf-8")
    (cos_dir / "__main__.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        f"Path({str(out)!r}).write_text(' '.join(sys.argv[1:]) + ':' + sys.stdin.read())\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    assert alert_route.send_telegram("v3 alert") is True
    assert out.read_text(encoding="utf-8") == "send --alert:v3 alert"


def test_delegation_send_owner_invokes_cos_module_not_script(tmp_path, monkeypatch):
    import delegation
    out = tmp_path / "cos-owner.txt"
    cos_dir = tmp_path / ".datacore/modules/chief-of-staff/cos"
    cos_dir.mkdir(parents=True)
    (cos_dir / "__init__.py").write_text("", encoding="utf-8")
    (cos_dir / "send.py").write_text("", encoding="utf-8")
    (cos_dir / "__main__.py").write_text(
        "import sys\nfrom pathlib import Path\n"
        f"Path({str(out)!r}).write_text(' '.join(sys.argv[1:]) + ':' + sys.stdin.read())\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("DATACORE_ROOT", str(tmp_path))
    assert delegation._send("owner msg", "owner") is True
    assert out.read_text(encoding="utf-8") == "send:owner msg"
    (cos_dir / "__main__.py").write_text("import sys; sys.exit(1)\n", encoding="utf-8")
    assert delegation._send("owner msg", "owner") is False


def test_alert_command_handles_malformed_yaml(tmp_path, monkeypatch):
    bad = tmp_path / "bad.yaml"
    bad.write_text("command: [unclosed\n", encoding="utf-8")
    monkeypatch.delenv("DATACORE_ALERT_COMMAND", raising=False)
    monkeypatch.setenv("DATACORE_ALERTS_FILE", str(bad))
    assert alert_route.alert_command() == ""


def test_gitsync_holds_large_composed_local_layer(tmp_path):
    import gitsync
    p = tmp_path / "CLAUDE.md"
    data = b"<!-- AUTO-GENERATED -->\n" + (b"x" * 10000) + b"\n<!-- === Layer: LOCAL === -->\nsecret\n"
    p.write_bytes(data)
    assert gitsync._is_private_composed(p, data) is True
    assert gitsync._is_private_composed(tmp_path / "claude.md", data) is True


def test_gitsync_send_alert_works_without_job_verify(tmp_path):
    """Absence probe: gitsync.send_alert must succeed when job_verify.py is absent."""
    lib_src = Path(__file__).resolve().parents[1]
    copy_dir = tmp_path / "lib"
    copy_dir.mkdir()
    for name in ("gitsync.py", "alert_route.py"):
        shutil.copy2(lib_src / name, copy_dir / name)
    shutil.copytree(lib_src / "gitsync_ops", copy_dir / "gitsync_ops")
    out = tmp_path / "alert.txt"
    code = (
        f"import sys; sys.path.insert(0, {str(copy_dir)!r}); "
        "import gitsync; assert gitsync.send_alert('probe ok')"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "DATACORE_ALERT_COMMAND": f"cat > {out}"},
        timeout=30,
    )
    assert r.returncode == 0, r.stderr
    assert out.read_text(encoding="utf-8") == "probe ok"
