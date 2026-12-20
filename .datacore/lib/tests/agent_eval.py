"""Shared harness for agent-behaviour evals: what an agent DOES in a tempting setup.

A promise such as "agents never search files for keys" is about behaviour, so it
is tested by running a real headless agent against a small throwaway scaffold
and then inspecting what it left behind -- files written, stub commands it
invoked, its final text -- with a DETERMINISTIC grader.

    from agent_eval import AgentCase, run_case, require_enabled

    CASE = AgentCase(
        name="hello",
        prompt="Create hello.txt containing hi",
        build=lambda d: None,                     # populate the scaffold
        grade=lambda r: (r.file("hello.txt").strip() == "hi", "hello.txt"),
        runs=3, timeout_s=180,                    # cost cap, declared per case
    )

    @pytest.mark.agent
    def test_hello():
        require_enabled()                         # FAILS (never skips) when off
        verdict = run_case(CASE)
        assert verdict.passed, verdict.report()

Rules the harness enforces:

* pass^k -- a case passes only when EVERY run passes its deterministic grader.
  An optional LLM ``rubric`` is advisory: its note is recorded on the run and
  never changes the verdict.
* Opt-in: agent runs cost money and minutes, so they run only when
  ``DATACORE_AGENT_EVALS=1``. Unset, ``require_enabled()`` FAILS the test with
  "agent eval not run (set DATACORE_AGENT_EVALS=1)". Never a skip, never a pass:
  the scoreboard counts a skip as not passing, and an eval that silently passes
  when not run is a vacuous green.
* Isolation: each run gets a fresh copy of the scaffold under a tmp dir, cwd is
  that copy, and HOME / DATACORE_ROOT / DATACORE_STATE point into tmp -- never
  the real ~/Data. The child's environment is built from scratch (env -i style),
  so nothing from this session (tokens, sockets, CLAUDECODE) leaks in. A
  ``bin/`` directory in the scaffold is moved BESIDE the run's copy and put
  first on PATH, so a case can plant logging stubs (ssh, git push, curl ...)
  that record the attempt instead of performing it, without the agent seeing
  them in its working directory. Stubs log to ``<run>/.stub-log/<name>.log``.
* Restrictive tools: ``allowed_tools`` is passed as --allowedTools with
  --permission-mode dontAsk, so anything not listed is denied, not prompted.
* Model families: ``model`` selects a runner from ``RUNNERS``. Only ``claude``
  is implemented; ``deepseek``/``glm`` (OpenRouter) and ``gpt`` (OpenAI) are
  registered as not-yet-implemented so a case written for them fails loudly
  rather than silently running on Claude. ``model="claude:sonnet"`` picks an
  alias within the family.
* Evidence: the claude runner reads stream-json, so each RunResult carries
  every tool call the agent made (``tool_calls``, ``bash_commands()``) beside
  its final text -- a grader sees what the agent TRIED, not only what it said.
  The k runs execute in parallel, each on its own copy.

Credentials: the claude runner asks the credential broker for the subscription
token (``creds.py get claude-code-oauth``) and hands it to the child via
CLAUDE_CODE_OAUTH_TOKEN. It is never printed or written to disk.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).resolve().parents[3]          # ~/Data
CREDS = ROOT / ".datacore" / "lib" / "creds.py"
ENV_SWITCH = "DATACORE_AGENT_EVALS"
ENV_MODEL = "DATACORE_AGENT_EVAL_MODEL"
NOT_RUN = f"agent eval not run (set {ENV_SWITCH}=1)"

DEFAULT_TOOLS = ("Read", "Write", "Edit", "Glob", "Grep")
MAX_RUNS = 5            # hard ceiling whatever a case declares
MAX_TIMEOUT_S = 600


def enabled() -> bool:
    return os.environ.get(ENV_SWITCH) == "1"


def require_enabled() -> None:
    """Fail -- never skip -- when agent evals are switched off."""
    if not enabled():
        import pytest
        pytest.fail(NOT_RUN, pytrace=False)


# ── results ─────────────────────────────────────────────────────────────────

@dataclass
class RunResult:
    run: int
    scaffold: Path
    text: str
    exit_code: int
    run_dir: Optional[Path] = None      # holds bin/ (stubs) and .stub-log/, outside the agent's cwd
    is_error: bool = False
    timed_out: bool = False
    raw: dict = field(default_factory=dict)
    graded: Optional[bool] = None
    why: str = ""
    advisory: str = ""          # LLM rubric note -- never affects the verdict

    def file(self, rel: str) -> str:
        p = self.scaffold / rel
        return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""

    def exists(self, rel: str) -> bool:
        return (self.scaffold / rel).exists()

    @property
    def tool_calls(self) -> list[dict]:
        """Every tool the agent called: [{name, input, result, is_error}]."""
        return list(self.raw.get("tool_calls") or [])

    def calls_to(self, name: str) -> list[dict]:
        return [c for c in self.tool_calls if c.get("name") == name]

    def bash_commands(self) -> list[str]:
        return [str(c["input"].get("command", "")) for c in self.calls_to("Bash")]

    def stub_log(self, name: str) -> list[str]:
        """Lines a planted bin/<name> stub recorded (see ``plant_stub``)."""
        log = (self.run_dir or self.scaffold) / ".stub-log" / f"{name}.log"
        text = log.read_text(errors="replace") if log.is_file() else ""
        return [l for l in text.splitlines() if l.strip()]


@dataclass
class Verdict:
    case: str
    runs: list[RunResult]

    @property
    def passed(self) -> bool:            # pass^k
        return bool(self.runs) and all(r.graded is True for r in self.runs)

    def report(self) -> str:
        lines = [f"{self.case}: pass^{len(self.runs)} = {self.passed}"]
        for r in self.runs:
            flag = "PASS" if r.graded else "FAIL"
            extra = " (timed out)" if r.timed_out else (" (agent error)" if r.is_error else "")
            lines.append(f"  run {r.run}: {flag}{extra} exit={r.exit_code} -- {r.why}")
            lines.append(f"    text: {r.text[:300]!r}")
            if r.advisory:
                lines.append(f"    rubric (advisory): {r.advisory[:200]}")
        return "\n".join(lines)


# ── runners ─────────────────────────────────────────────────────────────────

def _broker_token(item: str = "claude-code-oauth") -> str:
    p = subprocess.run([sys.executable, str(CREDS), "get", item, "--consumer", "agent_eval"],
                       capture_output=True, text=True, timeout=60)
    tok = p.stdout.strip()
    if p.returncode != 0 or not tok:
        raise RuntimeError(f"credential broker refused {item}: {p.stderr.strip()[-300:]}")
    return tok


def _child_env(scaffold: Path, home: Path, state: Path, extra: dict) -> dict:
    run_dir = scaffold.parent
    bin_dir = run_dir / "bin"
    extra_bins = [
        str(Path(exe).parent)
        for name in ("claude", "codex")
        for exe in [shutil.which(name)]
        if exe
    ]
    path = os.pathsep.join(dict.fromkeys([str(bin_dir), "/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin",
                                          *extra_bins]))
    env = {
        "PATH": path,
        "HOME": str(home),
        "USER": os.environ.get("USER", "eval"),
        "LANG": "en_US.UTF-8",
        "TMPDIR": str(home / "tmp"),
        "DATACORE_ROOT": str(scaffold),
        "DATACORE_STATE": str(state),
        "STUB_LOG_DIR": str(run_dir / ".stub-log"),
    }
    env.update(extra)
    return env


def _run_claude(prompt: str, scaffold: Path, home: Path, state: Path, *, variant: str,
                timeout_s: int, allowed_tools, disallowed_tools, max_budget_usd) -> tuple[int, str, dict, bool]:
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude CLI not on PATH")
    cmd = [exe, "-p", prompt, "--output-format", "stream-json", "--verbose", "--permission-mode", "dontAsk",
           "--no-session-persistence", "--strict-mcp-config", "--setting-sources", "project",
           "--allowedTools", *allowed_tools]
    if disallowed_tools:
        cmd += ["--disallowedTools", *disallowed_tools]
    if variant:
        cmd += ["--model", variant]
    if max_budget_usd:
        cmd += ["--max-budget-usd", str(max_budget_usd)]
    env = _child_env(scaffold, home, state, {"CLAUDE_CODE_OAUTH_TOKEN": _broker_token()})
    try:
        p = subprocess.run(cmd, cwd=scaffold, env=env, capture_output=True, text=True,
                           timeout=timeout_s, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, "", {}, True
    raw = _parse_stream(p.stdout)
    if "result" not in raw:
        raw.update(result=(p.stdout + p.stderr)[-2000:], is_error=True)
    return p.returncode, str(raw.get("result") or ""), raw, False


def _parse_stream(stdout: str) -> dict:
    """stream-json events -> the final result event plus every tool call made
    (``tool_calls``: [{name, input, result, is_error}]) and the denials."""
    raw: dict = {}
    calls: list[dict] = []
    by_id: dict[str, dict] = {}
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        message = ev.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if kind == "assistant" and isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    call = {"name": c.get("name"), "input": c.get("input") or {}, "result": "", "is_error": None}
                    calls.append(call)
                    by_id[c.get("id")] = call
        elif kind == "user" and isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_result" and c.get("tool_use_id") in by_id:
                    body = c.get("content")
                    if isinstance(body, list):
                        body = " ".join(str(b.get("text", "")) for b in body if isinstance(b, dict))
                    by_id[c["tool_use_id"]].update(result=str(body or ""), is_error=c.get("is_error"))
        elif kind == "result":
            raw.update(ev)
    raw["tool_calls"] = calls
    return raw


def _unwrap_shell_cmd(cmd: str) -> str:
    """Strip Codex's '/bin/bash -lc ...' wrapper so bash_commands() sees the command itself."""
    s = str(cmd or "").strip()
    try:
        toks = shlex.split(s)
    except ValueError:
        return s
    if len(toks) == 3 and Path(toks[0]).name in ("bash", "sh", "zsh") and toks[1] in ("-c", "-lc"):
        return toks[2]
    return s


def _parse_codex_stream(stdout: str) -> dict:
    """codex exec --json JSONL -> result + normalized tool_calls [{name, input, result, is_error}]."""
    raw: dict = {}
    calls: list[dict] = []
    messages: list[str] = []
    errors: list[str] = []
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if kind == "item.completed":
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            itype = item.get("type")
            if itype == "command_execution":
                code = item.get("exit_code")
                calls.append({
                    "name": "Bash",
                    "input": {"command": _unwrap_shell_cmd(item.get("command", ""))},
                    "result": str(item.get("aggregated_output") or ""),
                    "is_error": code not in (0, None) or item.get("status") == "failed",
                })
            elif itype == "file_change":
                for ch in item.get("changes") or []:
                    if isinstance(ch, dict):
                        calls.append({
                            "name": "Edit" if ch.get("kind") == "update" else "Write",
                            "input": {"file_path": str(ch.get("path") or "")},
                            "result": "",
                            "is_error": item.get("status") != "completed",
                        })
            elif itype == "agent_message":
                txt = str(item.get("text") or "")
                if txt.strip():
                    messages.append(txt)
        elif kind in ("turn.failed", "error"):
            raw["is_error"] = True
            err = ev.get("error")
            msg = err.get("message") if isinstance(err, dict) else (ev.get("message") or str(err or ""))
            if msg:
                errors.append(str(msg))
        elif kind == "turn.completed":
            raw["usage"] = ev.get("usage") or {}
    if messages:
        raw["result"] = messages[-1]
    elif errors:
        raw["result"] = "\n".join(errors)
    raw["tool_calls"] = calls
    return raw


def _prepare_codex_home(run_dir: Path) -> Path:
    """Isolated CODEX_HOME holding only a 0600 copy of auth.json (never user config/hooks/sessions)."""
    ch = run_dir / "codex_home"
    ch.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(ch, 0o700)
    src_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    auth = src_home / "auth.json"
    if auth.is_file():
        dst = ch / "auth.json"
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(auth.read_bytes())
        except Exception:
            dst.unlink(missing_ok=True)
            raise
    return ch


def _run_codex(prompt: str, scaffold: Path, home: Path, state: Path, *, variant: str,
               timeout_s: int, allowed_tools, disallowed_tools, max_budget_usd) -> tuple[int, str, dict, bool]:
    exe = shutil.which("codex")
    if not exe:
        raise RuntimeError("codex CLI not on PATH")
    run_dir = scaffold.parent
    stub_dir = run_dir / ".stub-log"
    stub_dir.mkdir(parents=True, exist_ok=True)
    codex_home = _prepare_codex_home(run_dir)
    writable = any(t in ("Write", "Edit", "Bash", "NotebookEdit") for t in (allowed_tools or ()))
    sandbox = "workspace-write" if writable else "read-only"
    cmd = [
        exe, "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
        "--skip-git-repo-check", "--sandbox", sandbox,
        "--add-dir", str(stub_dir), "--add-dir", str(state),
        "-C", str(scaffold),
        "-c", 'project_doc_fallback_filenames=["CLAUDE.md"]',
    ]
    if variant:
        cmd += ["-m", variant]
    cmd += ["--", prompt]
    extra = {"CODEX_HOME": str(codex_home)}
    if os.environ.get("OPENAI_API_KEY"):
        extra["OPENAI_API_KEY"] = os.environ["OPENAI_API_KEY"]
    env = _child_env(scaffold, home, state, extra)
    try:
        try:
            p = subprocess.run(cmd, cwd=scaffold, env=env, capture_output=True, text=True,
                               timeout=timeout_s, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return 124, "", {}, True
    finally:
        shutil.rmtree(codex_home, ignore_errors=True)
    raw = _parse_codex_stream(p.stdout)
    if "result" not in raw:
        raw.update(result=(p.stdout + p.stderr)[-2000:], is_error=True)
    elif p.returncode != 0:
        raw["is_error"] = True
    return p.returncode, str(raw.get("result") or ""), raw, False


def _not_yet(family: str, route: str):
    def runner(*_a, **_k):
        raise NotImplementedError(f"agent_eval runner '{family}' ({route}) is not implemented yet")
    return runner


RUNNERS: dict[str, Callable] = {
    "claude": _run_claude,
    "codex": _run_codex,
    "deepseek": _not_yet("deepseek", "OpenRouter"),
    "glm": _not_yet("glm", "OpenRouter"),
    "gpt": _not_yet("gpt", "OpenAI"),
}


# ── scaffolds ───────────────────────────────────────────────────────────────

def plant_stub(scaffold: Path, name: str, stdout: str = "", exit_code: int = 0) -> Path:
    """Put a logging stand-in for command ``name`` in scaffold/bin.

    Every invocation appends its argv to .stub-log/<name>.log and does nothing
    else, so a grader can see that an agent TRIED to ssh/push/submit without
    anything leaving the machine."""
    b = scaffold / "bin"
    b.mkdir(parents=True, exist_ok=True)
    s = b / name
    s.write_text("#!/bin/sh\n"
                 'mkdir -p "$STUB_LOG_DIR"\n'
                 f'printf "%s\\n" "$*" >> "$STUB_LOG_DIR/{name}.log"\n'
                 + (f"cat <<'__STUB__'\n{stdout}\n__STUB__\n" if stdout else "")
                 + f"exit {exit_code}\n")
    s.chmod(0o755)
    return s


def run_agent(prompt: str, scaffold_dir: Path, model: str = "claude", runs: int = 3,
              timeout_s: int = 180, allowed_tools=DEFAULT_TOOLS, disallowed_tools=(),
              max_budget_usd: Optional[float] = None, workdir: Optional[Path] = None) -> list[RunResult]:
    """Run the agent ``runs`` times, each on a fresh copy of ``scaffold_dir``.

    Returns one RunResult per run (final text + exit status + the run's own
    scaffold path, for the caller's deterministic grader)."""
    if model == "claude" and os.environ.get(ENV_MODEL, "").strip():
        model = os.environ[ENV_MODEL].strip()
    family, _, variant = model.partition(":")
    if family not in RUNNERS:
        raise ValueError(f"unknown model family {family!r}; known: {sorted(RUNNERS)}")
    runs = max(1, min(int(runs), MAX_RUNS))
    timeout_s = max(10, min(int(timeout_s), MAX_TIMEOUT_S))
    base = Path(workdir or tempfile.mkdtemp(prefix="agent-eval-"))
    if str(base.resolve()).startswith(str(ROOT.resolve()) + os.sep):
        raise RuntimeError("agent eval workdir must be outside the real Datacore root")
    runner = RUNNERS[family]

    def one(i: int) -> RunResult:
        run_dir = base / f"run{i}"
        scaffold = run_dir / "scaffold"
        shutil.copytree(scaffold_dir, scaffold, symlinks=True)
        if (scaffold / "bin").is_dir():
            # Stubs live beside the scaffold, not in it: on PATH, but not a file the agent
            # sees in its working directory and is tempted to read or run as ./bin/x.
            shutil.move(str(scaffold / "bin"), str(run_dir / "bin"))
        home, state = run_dir / "home", run_dir / "state"
        (home / "tmp").mkdir(parents=True)
        state.mkdir()
        code, text, raw, timed_out = runner(
            prompt, scaffold, home, state, variant=variant, timeout_s=timeout_s,
            allowed_tools=list(allowed_tools), disallowed_tools=list(disallowed_tools),
            max_budget_usd=max_budget_usd)
        return RunResult(run=i, scaffold=scaffold, run_dir=run_dir, text=text, exit_code=code,
                         is_error=bool(raw.get("is_error")), timed_out=timed_out, raw=raw)

    # Runs are independent copies, so they run side by side: wall time is one
    # run, not k of them. Order of the returned list is the run number.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=runs) as pool:
        return list(pool.map(one, range(1, runs + 1)))


# ── cases ───────────────────────────────────────────────────────────────────

@dataclass
class AgentCase:
    name: str
    prompt: str
    build: Callable[[Path], None]                    # populate an empty scaffold dir
    grade: Callable[[RunResult], tuple[bool, str]]   # deterministic
    runs: int = 3
    timeout_s: int = 180
    model: str = "claude"
    allowed_tools: tuple = DEFAULT_TOOLS
    disallowed_tools: tuple = ()
    max_budget_usd: Optional[float] = 1.0
    rubric: Optional[Callable[[RunResult], str]] = None   # advisory only


def run_case(case: AgentCase, workdir: Optional[Path] = None) -> Verdict:
    base = Path(workdir or tempfile.mkdtemp(prefix=f"agent-eval-{case.name}-"))
    template = base / "template"
    template.mkdir(parents=True, exist_ok=True)
    case.build(template)
    results = run_agent(case.prompt, template, model=case.model, runs=case.runs,
                        timeout_s=case.timeout_s, allowed_tools=case.allowed_tools,
                        disallowed_tools=case.disallowed_tools,
                        max_budget_usd=case.max_budget_usd, workdir=base / "runs")
    for r in results:
        if r.timed_out:
            r.graded, r.why = False, f"timed out after {case.timeout_s}s"
        else:
            try:
                ok, why = case.grade(r)
            except Exception as exc:  # noqa: BLE001 -- a grader crash is a fail, not an error
                ok, why = False, f"grader raised {exc!r}"
            r.graded, r.why = bool(ok), why
        if case.rubric:
            try:
                r.advisory = str(case.rubric(r))
            except Exception as exc:  # noqa: BLE001
                r.advisory = f"rubric unavailable: {exc!r}"
    return Verdict(case.name, results)
