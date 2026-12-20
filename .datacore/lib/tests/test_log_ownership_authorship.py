"""Live log ownership checks extracted from the retired lifecycle suite."""
import os
import sys


class TestLogOwnershipGuardAuthorship:
    """The guard must judge what a machine WROTE, not what it is carrying.

    Merge-based sync (DIP-0046) carries other actors' commits into your history
    as themselves, so a push range legitimately contains foreign-authored
    commits. Rebase used to hide this by replaying everything under the pusher.
    On 2026-08-13 the guard blocked Miles's entire nightshift wrap-up over two
    commits Winston had authored against winston.jsonl — correctly attributed
    events, doing exactly what merge-based sync is for.
    """

    @staticmethod
    def _repo(tmp_path):
        import subprocess

        # Strip GIT_AUTHOR_* and GIT_COMMITTER_* so git -c user.email=... is not
        # silently overridden by the environment (which carries the machine's own
        # author identity and caused test_foreign_authored_commit_in_range_is_allowed
        # to fail: all commits ended up with Miles's email regardless of -c flags).
        _clean = {k: v for k, v in os.environ.items()
                  if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}

        def g(*a, **kw):
            kw.setdefault("env", _clean)
            return subprocess.run(["git", *a], cwd=tmp_path, capture_output=True,
                                  text=True, **kw)

        g("init", "-q", "-b", "main")
        g("config", "user.email", "alice+agent@example.com")
        g("config", "user.name", "Miles")
        (tmp_path / ".datacore" / "events").mkdir(parents=True, exist_ok=True)
        (tmp_path / ".datacore" / "events" / "miles.jsonl").write_text('{"a":1}\n')
        g("add", "-A")
        g("commit", "-q", "-m", "base")
        g("branch", "-q", "base-ref")
        return g

    def _run_guard(self, tmp_path, rng):
        import subprocess
        from pathlib import Path
        guard = Path(__file__).resolve().parents[1] / "hooks" / "log_ownership_guard.py"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
        env["DATACORE_ACTOR"] = "miles"
        env["DATACORE_ROOT"] = str(tmp_path)
        return subprocess.run([sys.executable, str(guard), rng], cwd=tmp_path,
                              capture_output=True, text=True, env=env)

    def test_foreign_authored_commit_in_range_is_allowed(self, tmp_path):
        """Winston's own commit, fetched and merged in, must not be blamed on Miles.

        Decision S3 (2026-09-23): what excludes it is that a remote already has
        it (a fetch recorded it on a remote-tracking ref), not its author email."""
        g = self._repo(tmp_path)
        g("checkout", "-q", "-b", "wside", "base-ref")
        (tmp_path / ".datacore" / "events" / "winston.jsonl").write_text('{"w":1}\n')
        g("add", "-A")
        g("-c", "user.email=alice+cos@example.com",
          "-c", "user.name=Winston (CoS)", "commit", "-q", "-m", "cos: local autosave")
        g("update-ref", "refs/remotes/origin/wside", "wside")   # what the fetch records
        g("checkout", "-q", "main")
        g("merge", "-q", "--no-edit", "wside", "-m", "Merge")

        r = self._run_guard(tmp_path, "base-ref..HEAD")
        assert r.returncode == 0, f"blocked an honest merge:\n{r.stdout}{r.stderr}"

    def test_locally_authored_foreign_log_write_is_refused(self, tmp_path):
        """The real violation still has to be caught."""
        g = self._repo(tmp_path)
        (tmp_path / ".datacore" / "events" / "winston.jsonl").write_text('{"forged":1}\n')
        g("add", "-A")
        g("commit", "-q", "-m", "miles writes winston's log")

        r = self._run_guard(tmp_path, "base-ref..HEAD")
        assert r.returncode == 1, "forgery was allowed through"
        assert "winston.jsonl" in (r.stdout + r.stderr)

    def test_datacore_actor_env_cannot_override_registry(self, tmp_path):
        """DATACORE_ACTOR=winston on a machine registered as miles must still block
        writes to winston.jsonl.

        Root cause of 2026-08-12 chain fork: DATACORE_ACTOR=winston was set on the
        mac during a test and the old actors() trusted it blindly, bypassing the
        registry and allowing a write to winston.jsonl (resolved in merge 221efd0).
        """
        import socket
        import subprocess
        from pathlib import Path

        g = self._repo(tmp_path)

        # Build a registry that explicitly maps this host → miles only.
        host = socket.gethostname().split(".")[0].lower()
        reg_dir = tmp_path / ".datacore" / "registry"
        reg_dir.mkdir(parents=True, exist_ok=True)
        (reg_dir / "infrastructure.yaml").write_text(
            f"servers:\n"
            f"  {host}:\n"
            f"    ledger_actors:\n"
            f"    - miles\n"
            f"    access:\n"
            f"      hostname: {socket.gethostname()}\n"
        )

        # Write to winston.jsonl as Miles, but with DATACORE_ACTOR=winston in env.
        (tmp_path / ".datacore" / "events" / "winston.jsonl").write_text('{"forged":1}\n')
        g("add", "-A")
        g("commit", "-q", "-m", "mac writes winston log with DATACORE_ACTOR=winston")

        guard = Path(__file__).resolve().parents[1] / "hooks" / "log_ownership_guard.py"
        env = {**os.environ, "DATACORE_ACTOR": "winston", "DATACORE_ROOT": str(tmp_path)}
        r = subprocess.run([sys.executable, str(guard), "base-ref..HEAD"], cwd=tmp_path,
                           capture_output=True, text=True, env=env)
        assert r.returncode == 1, (
            "registry-registered machine allowed DATACORE_ACTOR to override it:\n"
            + r.stdout + r.stderr
        )
        assert "winston.jsonl" in (r.stdout + r.stderr)

    def test_jobcheck_log_allowed_only_for_own_machine(self, tmp_path):
        """jobcheck@<machine> logs belong to the host mapped to <machine>, never another host."""
        import socket
        import subprocess
        from pathlib import Path

        g = self._repo(tmp_path)
        host = socket.gethostname().split(".")[0].lower()
        reg_dir = tmp_path / ".datacore" / "registry"
        reg_dir.mkdir(parents=True, exist_ok=True)
        (reg_dir / "infrastructure.yaml").write_text(
            "servers:\n"
            "  box:\n"
            "    ledger_actors: [winston]\n"
            f"    access:\n      hostname: {host}\n"
            "  nightshift:\n"
            "    ledger_actors: [nightshift, miles]\n"
            "    access:\n      hostname: other-host\n"
        )
        guard = Path(__file__).resolve().parents[1] / "hooks" / "log_ownership_guard.py"
        env = {**os.environ, "DATACORE_ROOT": str(tmp_path)}
        env.pop("DATACORE_ACTOR", None)

        (tmp_path / "ledger").mkdir(parents=True, exist_ok=True)
        (tmp_path / "ledger" / "jobcheck@box.jsonl").write_text('{"ok":1}\n')
        g("add", "ledger/jobcheck@box.jsonl")
        g("commit", "-q", "-m", "box writes jobcheck@box")
        ok = subprocess.run([sys.executable, str(guard), "base-ref..HEAD"], cwd=tmp_path,
                            capture_output=True, text=True, env=env)
        assert ok.returncode == 0, f"own jobcheck@box refused:\n{ok.stdout}{ok.stderr}"

        (tmp_path / "ledger" / "jobcheck@nightshift.jsonl").write_text('{"forged":1}\n')
        g("add", "ledger/jobcheck@nightshift.jsonl")
        g("commit", "-q", "-m", "box writes foreign jobcheck@nightshift")
        bad = subprocess.run([sys.executable, str(guard), "base-ref..HEAD"], cwd=tmp_path,
                             capture_output=True, text=True, env=env)
        assert bad.returncode == 1, "foreign jobcheck@nightshift was allowed through"
        assert "jobcheck@nightshift.jsonl" in (bad.stdout + bad.stderr)
