"""The runner's agent executor: the real agent (lib/executors) behind the runner's one function.

Written in the fat-loss sandbox before the code, and extended by the live one-task trial (5 December 2026).
"""
from types import SimpleNamespace

import pytest

import taskrun_agent as T


class Fake:
    def __init__(self, text="", error=None, cost=7):
        self.result = SimpleNamespace(text=text, error=error, cost_cents=cost, model="m")
        self.calls = []

    def run(self, prompt, **kw):
        self.calls.append((prompt, kw))
        return self.result


TASK = {"id": "t1", "title": "Write the report", "state": "TODO",
        "properties": {"DONE_WHEN": "a report states X", "SURFACE": "one report file", "BOUNDARY": "read-only"},
        "body": "Context here."}


def adapter(fake, spent=None):
    return T.live(fake, workdir="/data", inbox="2-datacore/0-inbox", spent=(spent if spent is not None else []).append)


def test_a_finished_run_is_finished_and_the_agent_works_in_the_workdir():
    fake = Fake(text="done: wrote 2-datacore/0-inbox/x.md")
    outcome, output = T.live(fake, workdir="/data", inbox="2-datacore/0-inbox", spent=[].append,
                             delivered=lambda text: True)(TASK, False, 60)
    assert outcome == "finished" and "wrote" in output
    prompt, kw = fake.calls[0]
    assert kw["cwd"] == "/data" and kw["timeout_s"] == 60


def test_the_prompt_carries_done_when_surface_boundary_and_the_delivery_rule():
    fake = Fake(text="ok")
    adapter(fake)(TASK, False, 60)
    prompt = fake.calls[0][0]
    for needed in ("Write the report", "a report states X", "one report file", "read-only",
                   "2-datacore/0-inbox", "never commit"):
        assert needed in prompt


def test_a_usage_limit_is_a_limit():
    outcome, _ = adapter(Fake(text="", error="executor 'claude-code' failed: Claude usage limit reached"))(TASK, False, 60)
    assert outcome == "limit"


def test_a_weekly_or_session_limit_is_a_limit_too():
    """6 December: the weekly limit's own wording has no "usage limit" in it; each task would be set aside in turn."""
    for said in ("You've hit your weekly limit \u00b7 resets Dec 10 at 3am", "You've hit your session limit",
                 "You've hit your limit \u00b7 resets 5pm"):
        err = f"claude reported error: api_error_status=429; {said}"
        assert adapter(Fake(error=err))(TASK, False, 60)[0] == "limit", said
    assert adapter(Fake(error="claude reported error: the file is over the size limit"))(TASK, False, 60)[0] == "unknown"


def test_a_timeout_or_any_other_error_is_unknown():
    for err in ("executor 'claude-code' timed out after 60s: x", "executor 'claude-code' failed: exit 1"):
        outcome, _ = adapter(Fake(error=err))(TASK, False, 60)
        assert outcome == "unknown"


def test_empty_output_without_an_error_is_unknown():
    assert adapter(Fake(text="   "))(TASK, False, 60)[0] == "unknown"


def test_plan_only_never_starts_the_agent_for_real():
    fake = Fake(text="ok")
    adapter(fake)(TASK, True, 60)
    assert fake.calls == []


def test_the_spend_goes_to_the_callback_not_the_old_ledger(monkeypatch):
    spent = []
    monkeypatch.delenv("DATACORE_NO_SPEND", raising=False)
    adapter(Fake(text="ok", cost=12), spent)(TASK, False, 60)
    assert spent == [{"task": "t1", "cost_cents": 12, "model": "m"}]
    import os
    assert os.environ.get("DATACORE_NO_SPEND") == "1"



def test_an_answer_that_delivered_no_file_is_not_a_success(tmp_path):
    """Found by the live trial: every tool call was refused, the agent said so, and the runner set REVIEW.
    The check looks for the delivered file itself: a headless answer may end in the memory footer alone."""
    (tmp_path / "inbox").mkdir()
    run = lambda text: T.live(Fake(text=text), workdir=str(tmp_path), inbox="inbox", spent=[].append)(TASK, False, 60)
    assert run("Files written: none")[0] == "unknown"
    (tmp_path / "inbox" / "nightshift-other-report.md").write_text("x")
    assert run("Memory — none")[0] == "unknown"
    (tmp_path / "inbox" / "nightshift-t1-report.md").write_text("x")  # left by an earlier attempt
    assert run("Memory — none")[0] == "unknown"



def test_a_surface_that_names_a_folder_is_where_the_work_lands(tmp_path):
    """Owner, 6 December: a task's own SURFACE wins over the inbox-first rule. SURFACE is free text;
    the first folder it names that exists in the installation is the landing place, else the inbox."""
    (tmp_path / "sp" / "1-tracks" / "dev" / "reports").mkdir(parents=True)
    (tmp_path / "sp" / "0-inbox").mkdir(parents=True)
    task = lambda s: {**TASK, "properties": {**TASK["properties"], "SURFACE": s}}
    here = lambda s: T.landing(task(s), str(tmp_path), "sp/0-inbox")
    assert here("One report file under sp/1-tracks/dev/reports/; it reads lib/x.py") == "sp/1-tracks/dev/reports"
    for elsewhere in ("plur.ai/blog", "box", "sp/no-such-folder/", "../sp/0-inbox/", "/etc/"):
        assert here(elsewhere) == "sp/0-inbox", elsewhere
    assert T.landing(TASK | {"properties": {}}, str(tmp_path), "sp/0-inbox") == "sp/0-inbox"
    fake = Fake(text="ok")
    T.live(fake, workdir=str(tmp_path), inbox="sp/0-inbox", spent=[].append)(
        task("One report file under sp/1-tracks/dev/reports/"), False, 60)
    assert "sp/1-tracks/dev/reports/" in fake.calls[0][0]


def test_a_new_file_in_the_surface_folder_is_delivered_an_old_one_is_not(tmp_path):
    import os
    reports = tmp_path / "sp" / "reports"
    reports.mkdir(parents=True)
    (tmp_path / "sp" / "0-inbox").mkdir()
    old = reports / "2026-11-01-old-report.md"
    old.write_text("x")
    os.utime(old, (1, 1))
    task = {**TASK, "properties": {**TASK["properties"], "SURFACE": "a report in sp/reports/"}}

    class Writes(Fake):
        def run(self, prompt, **kw):
            (reports / "2026-12-06-new-report.md").write_text("y")
            return super().run(prompt, **kw)

    run = lambda fake: T.live(fake, workdir=str(tmp_path), inbox="sp/0-inbox", spent=[].append)(task, False, 60)
    assert run(Fake(text="Memory — none"))[0] == "unknown"
    assert run(Writes(text="Memory — none"))[0] == "finished"



def test_without_a_fixed_inbox_the_tasks_own_space_gives_it(tmp_path):
    (tmp_path / "2-sp" / "0-inbox").mkdir(parents=True)
    fake = Fake(text="ok")
    T.live(fake, workdir=str(tmp_path), inbox=None, spent=[].append)({**TASK, "space": str(tmp_path / "2-sp")}, False, 60)
    assert "2-sp/0-inbox/" in fake.calls[0][0]


def test_a_stale_file_named_for_the_task_is_not_a_delivery_but_one_in_a_subfolder_is(tmp_path):
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "nightshift-t1-old.md").write_text("from an earlier attempt")

    class Writes(Fake):
        def run(self, prompt, **kw):
            (tmp_path / "inbox" / "sub").mkdir()
            (tmp_path / "inbox" / "sub" / "report.md").write_text("new")
            return super().run(prompt, **kw)
    run = lambda fake: T.live(fake, workdir=str(tmp_path), inbox="inbox", spent=[].append)(TASK, False, 60)
    assert run(Fake(text="done"))[0] == "unknown"
    assert run(Writes(text="done"))[0] == "finished"


def test_the_landing_folder_stays_inside_the_installation(tmp_path):
    import os
    (tmp_path / "data" / "sp" / "0-inbox").mkdir(parents=True)
    (tmp_path / "data" / ".git").mkdir()
    (tmp_path / "outside").mkdir()
    os.symlink(tmp_path / "outside", tmp_path / "data" / "sp" / "link")
    task = lambda s: {**TASK, "properties": {"SURFACE": s}}
    for s in ("./", ".git/", "sp/link/", "sp/../../outside/"):
        assert T.landing(task(s), str(tmp_path / "data"), "sp/0-inbox") == "sp/0-inbox", s


def test_only_a_usage_limit_is_a_limit():
    assert adapter(Fake(error="executor failed: time limit 60s exceeded"))(TASK, False, 60)[0] == "unknown"
    assert adapter(Fake(error="executor failed: Claude usage limit reached"))(TASK, False, 60)[0] == "limit"


def test_plan_only_work_waits_for_approval_instead_of_running():
    fake = Fake(text="ok")
    outcome, output = adapter(fake)(TASK, True, 60)
    assert fake.calls == [] and outcome == "finished" and "approv" in output


def test_the_ledger_and_log_are_never_a_delivery(tmp_path):
    """The runner's own spend line is written into the space's log during the task (re-review N8)."""
    (tmp_path / "sp" / "log").mkdir(parents=True)
    task = {**TASK, "space": str(tmp_path / "sp"), "properties": {"SURFACE": "sp/"}}

    class Logs(Fake):
        def run(self, prompt, **kw):
            (tmp_path / "sp" / "log" / "spend.jsonl").write_text("{}")
            (tmp_path / "sp" / "ledger").mkdir(exist_ok=True)
            (tmp_path / "sp" / "ledger" / "w@x.jsonl").write_text("{}")
            return super().run(prompt, **kw)
    assert T.live(Logs(text="done"), workdir=str(tmp_path), inbox=None, spent=[].append)(task, False, 60)[0] == "unknown"


def test_a_surface_naming_the_ledger_or_log_folder_lands_in_the_inbox(tmp_path):
    (tmp_path / "sp" / "log").mkdir(parents=True)
    (tmp_path / "sp" / "ledger").mkdir()
    for s in ("sp/log/", "sp/ledger/"):
        assert T.landing({**TASK, "properties": {"SURFACE": s}}, str(tmp_path), "sp/0-inbox") == "sp/0-inbox", s


def test_the_agent_runs_under_the_commit_guard_and_the_runner_does_not(monkeypatch):
    """NIGHTSHIFT_RUN=1 makes the pre-commit hook refuse a commit on a code repository's main branch. The old
    executor set it; here it covers the agent only, so the runner's own ledger commits are unchanged."""
    import os
    monkeypatch.delenv("NIGHTSHIFT_RUN", raising=False)
    seen = []

    class Fake:
        def run(self, *a, **kw):
            seen.append(os.environ.get("NIGHTSHIFT_RUN"))
            raise RuntimeError("died")
    execute = T.live(Fake(), ".", "inbox", lambda s: None)
    with pytest.raises(RuntimeError):
        execute({"id": "t1", "title": "x", "space": "."}, False, 1)
    assert seen == ["1"] and "NIGHTSHIFT_RUN" not in os.environ


def test_space_relative_surface_resolves_inside_task_space_and_appears_in_prompt(tmp_path):
    """Shared-space tasks (e.g. 8-firm / 3-firm) use space-relative SURFACE paths like 4-archive/drill/2026-12-20/."""
    import os
    space = tmp_path / "8-firm"
    (space / "0-inbox").mkdir(parents=True)
    (space / "4-archive").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    os.symlink(tmp_path / "outside", space / "escape")
    os.symlink(space / "ledger", space / "4-archive" / "to-ledger")

    task = {**TASK, "space": str(space), "properties": {"SURFACE": "4-archive/drill/2026-12-20/"}}
    # Even if a stray workdir/4-archive/drill/2026-12-20/ exists, the task's space wins.
    (tmp_path / "4-archive" / "drill" / "2026-12-20").mkdir(parents=True)
    assert T.landing(task, str(tmp_path), "8-firm/0-inbox") == "8-firm/4-archive/drill/2026-12-20"
    for bad in ("no-such-top/sub/", "escape/sub/", "4-archive/to-ledger/", "ledger/sub/", "../outside/"):
        assert T.landing({**task, "properties": {"SURFACE": bad}}, str(tmp_path), "8-firm/0-inbox") == "8-firm/0-inbox", bad

    class Writes(Fake):
        def run(self, prompt, **kw):
            out = space / "4-archive" / "drill" / "2026-12-20" / "out.txt"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text("tok")
            return super().run(prompt, **kw)

    fake = Writes(text="done")
    outcome, _ = T.live(fake, workdir=str(tmp_path), inbox=None, spent=[].append)(task, False, 60)
    assert outcome == "finished"
    prompt = fake.calls[0][0]
    assert f"Space: {space}" in prompt
    assert "8-firm/4-archive/drill/2026-12-20/" in prompt
