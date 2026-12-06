"""The Mac's daily nlm_auth_sync also hands Winston the Gemini Notebook
(notebooklm-py) login, so his morning podcast build never ages out silently
(owner, 2026-12-06). Never pushes a login that does not work locally; always
verifies the pushed copy with a live check; never prints the credential."""
import importlib.util
from pathlib import Path

LIB = Path(__file__).resolve().parents[1] / "lib"


def _load():
    spec = importlib.util.spec_from_file_location("nlm_auth_sync_t", LIB / "nlm_auth_sync.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_state(tmp_path):
    p = tmp_path / "storage_state.json"
    p.write_text('{"cookies": [{"name": "SECRET", "value": "do-not-print"}]}')
    return p


def test_dead_local_login_is_never_pushed(tmp_path, monkeypatch, capsys):
    m = _load()
    monkeypatch.setattr(m, "NB_STATE", _fake_state(tmp_path))
    sent = []
    monkeypatch.setattr(m, "_nb_local_ok", lambda: False)
    monkeypatch.setattr(m, "_run_input", lambda *a, **k: sent.append(a) or (0, ""))
    assert m.push_notebooklm("winston") == "FAIL"
    assert sent == []
    assert "do-not-print" not in capsys.readouterr().out


def test_push_streams_into_the_pod_and_verifies_live(tmp_path, monkeypatch, capsys):
    m = _load()
    monkeypatch.setattr(m, "NB_STATE", _fake_state(tmp_path))
    monkeypatch.setattr(m, "_nb_local_ok", lambda: True)
    calls = []

    def fake_input(cmd, data, timeout):
        calls.append(("install", cmd, data))
        return 0, ""

    def fake_run(cmd, timeout):
        calls.append(("verify", cmd))
        return 0, '{"status": "ok"}'

    monkeypatch.setattr(m, "_run_input", fake_input)
    monkeypatch.setattr(m, "_run", fake_run)
    assert m.push_notebooklm("winston") == "ok"
    kinds = [c[0] for c in calls]
    assert kinds == ["install", "verify"]
    install_cmd = " ".join(calls[0][1])
    assert "kubectl" in install_cmd and "storage_state.json" in install_cmd and "chmod 600" in install_cmd
    assert "auth check --test --json" in " ".join(calls[1][1])
    assert "do-not-print" not in capsys.readouterr().out


def test_failed_remote_check_is_reported_as_fail(tmp_path, monkeypatch):
    m = _load()
    monkeypatch.setattr(m, "NB_STATE", _fake_state(tmp_path))
    monkeypatch.setattr(m, "_nb_local_ok", lambda: True)
    monkeypatch.setattr(m, "_run_input", lambda cmd, data, timeout: (0, ""))
    monkeypatch.setattr(m, "_run", lambda cmd, timeout: (0, '{"status": "error"}'))
    assert m.push_notebooklm("winston") == "FAIL"
