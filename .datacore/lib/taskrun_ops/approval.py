"""Approval gate, owner pause/snooze controls, and git-escape checks for taskrun."""
import json
import re
import tempfile
from pathlib import Path

from taskrun_ops import facade as _tr


def is_canary(data):
    """The daily delegation canary's own task: the canary marker and exactly its fixed title and check. The marker
    on anything else approves nothing (owner, 6 December: the canary may run without a person's approval)."""
    import delegation
    if delegation.is_canary(data):  # the canary's form is defined once, in delegation.py (delegation DIP, section 5)
        return True
    old_fields = {"title", "state", "tags", "assignee", "check", "canary", "requested_by"}  # the old canary's create
    m = _tr().CANARY.fullmatch(str(data.get("title") or "")) if data.get("canary") is True else None
    if not m or set(data) - old_fields:  # a copy carrying anything more is not the canary (review, 13 December)
        return False
    src, out = m.groups()
    return data.get("check") == (f'test -f {out} && test "$(wc -l < {src} | tr -d " ")" '
                                 f'= "$(tr -d "[:space:]" < {out})"')


def chief_of_staff():
    """The roster's chief of staff (its role, never a name), whose approval counts for another agent's task (owner,
    6 December)."""
    try:
        import roster
        return roster.by_role("chief of staff")
    except Exception:
        return None


def names_a_person(value, is_person):
    """APPROVED_BY counts when it names a person: "gregor (2026-11-16, interactive session)" does, "winston" not."""
    m = re.match(r"\s*([\w.-]+)", value) if isinstance(value, str) else None
    return bool(m) and is_person(_tr().L.actor(m.group(1)))


def create_of(events, task):
    return next((e for e in events if e["task"] == task and e["type"] == "create"), None)


def approved(events, task, is_person, agent=None, runner=None):
    """See the module docstring; the reasons are in the tests' names (owner 17 November, reviews 6 December).
    A repeat's chain is walked in a loop, oldest first, each occurrence as it stood when the next was made (F1)."""
    tr = _tr()
    chain = [task]
    while True:
        c = tr.create_of(events, chain[-1])
        source = (c.get("data") or {}).get("previous") if c else None
        if not source or source in chain:
            break
        chain.append(source)
    ok = False
    for i in range(len(chain) - 1, 0, -1):
        made = tr.create_of(events, chain[i - 1])
        prior = [x for x in events if tr.L.order(x) < tr.L.order(made)]
        ok = tr._approved(prior, chain[i], is_person, agent, runner, ok)
    return tr._approved(events, task, is_person, agent, runner, ok)


def _event_voids_approval(e, data, who, is_person, runner, repair):
    if is_person(who):
        return False
    if _tr().CONTENT & set(data) or ("assignee" in data and e["writer"] != runner):
        return not (repair and who == "jobcheck")
    return bool(repair and data.get("reopen") and who != "jobcheck")


def _extract_approval_token(data):
    props = data.get("properties") if isinstance(data.get("properties"), dict) else {}
    return data.get("approved_by") or props.get("APPROVED_BY")


def _is_jobcheck_repair(who, data):
    if who != "jobcheck":
        return False
    key = str(data.get("key") or "")
    return key.startswith("repair:") and bool(data.get("job")) and bool(data.get("contract"))


def _made_by_actor(data, who):
    if who == "migration":
        author = data.get("author")
        if isinstance(author, str) and author:
            return _tr().L.actor(author)
    return who


def _creator_actor(data, who):
    tr = _tr()
    if who == "migration":
        author = data.get("author")
        return tr.L.actor(author) if isinstance(author, str) else None
    return tr.L.actor(who) if isinstance(who, str) else None


def _repeat_approved(e, who, is_person, runner, source_ok):
    if not source_ok:
        return False
    return e["writer"] == runner or is_person(who)


def _apply_create(state, idx, e, data, who, is_person, runner, source_ok):
    tr = _tr()
    state["changed_at"] = idx
    state["made_by"] = _made_by_actor(data, who)
    state["repair"] = _is_jobcheck_repair(who, data)
    if tr.is_canary(data) or state["repair"]:
        state["approved_at"] = idx
    if data.get("series") or data.get("previous"):
        if _repeat_approved(e, who, is_person, runner, source_ok):
            state["approved_at"] = idx
        return True
    if is_person(_creator_actor(data, who)):
        state["approved_at"] = idx
    return False


def _cos_approved(e, who, token, made_by, agent, repair):
    tr = _tr()
    cos = tr.chief_of_staff()
    if not cos or repair:
        return False
    if made_by == cos or agent == cos:
        return False
    if who != cos and not (who == "migration" and e["type"] == "create"):
        return False
    return tr.names_a_person(token, lambda a: a == cos)


def _token_approves(e, who, token, state, is_person, agent, person):
    tr = _tr()
    if not person and state["made_by"] is not None and who == state["made_by"]:
        return False
    if token is not None and token == state["standing"] and not person:
        return False
    if tr.names_a_person(token, is_person):
        return True
    return _cos_approved(e, who, token, state["made_by"], agent, state["repair"])


def _update_standing(data, token, state):
    if token is not None or "approved_by" in data or "properties" in data:
        state["standing"] = token


def _person_assigned(e, data, person, agent):
    return bool(e["type"] == "set" and person and agent and data.get("assignee") == agent)


def _approved_step(state, idx, e, is_person, agent, runner, source_ok):
    tr = _tr()
    data, who = e.get("data") or {}, tr.L.actor(e["writer"])
    if e["type"] == "create":
        if _apply_create(state, idx, e, data, who, is_person, runner, source_ok):
            return
    elif tr._event_voids_approval(e, data, who, is_person, runner, state["repair"]):
        state["changed_at"] = idx
    token = _extract_approval_token(data)
    person = is_person(who)
    ok = _token_approves(e, who, token, state, is_person, agent, person)
    _update_standing(data, token, state)
    if ok or _person_assigned(e, data, person, agent):
        state["approved_at"] = idx


def _approved(events, task, is_person, agent, runner, source_ok):
    """Approved as the work now stands (owner, 17 November): a person created it or assigned it, or it carries
    an APPROVED_BY naming a person, at or after the last change to what the work is by anyone not a person.
    A create's author field counts only on a migration's create (independent review, 6 December). A person's
    assignment counts only when it names this agent; any other writer's change of assignee voids, except the
    runner taking approved work on itself. A repeat inherits `source_ok`, its source occurrence's approval at its
    close, only when the runner or a person made it: `previous` alone is bookkeeping, not approval (final check F4)."""
    tr = _tr()
    state = {"approved_at": None, "changed_at": None, "made_by": None, "repair": False, "standing": None}
    ordered = sorted((e for e in events if e["task"] == task), key=tr.L.order)
    for idx, e in enumerate(ordered):
        if e["type"] in ("create", "set"):
            _approved_step(state, idx, e, is_person, agent, runner, source_ok)
    return state["approved_at"] is not None and state["approved_at"] >= state["changed_at"]


# --- the owner's pause --------------------------------------------------------------------

def _principal_aliases(agent, name, p):
    info = p if isinstance(p, dict) else {}
    writes = [str(w) for w in (info.get("writes_as") or [])]
    if agent != name and agent not in writes:
        return []
    aliases = [name, *writes]
    if info.get("display"):
        aliases.append(re.sub(r"[^a-z0-9]+", "-", str(info["display"]).lower()).strip("-"))
    return aliases


def agent_names(agent, principals=None):
    """Every name the agent's pause may be filed under: the actor, its roster entry's name, the names it writes as,
    and its display name as a slug ("Ms Example": ms-example). Unknown roster: the actor alone."""
    if principals is None:  # no roster file: the actor's own name; a roster that cannot be read raises (fail closed)
        import actor_identity
        principals = (actor_identity.principals() or {}) if Path(actor_identity.PRINCIPALS).exists() else {}
    names = [agent]
    for name, p in principals.items():
        names.extend(_principal_aliases(agent, name, p))
    return list(dict.fromkeys(names))


def _read_agent_control(policy_dir):
    try:
        raw = (policy_dir / _tr().AGENT_CONTROL).read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = "{}"
    control = json.loads(raw)
    if not isinstance(control, dict):
        raise ValueError("the agent control is not a mapping")
    return control


def _paused_names(control, names):
    stopped = []
    for name in names:
        entry = control.get(name)
        if entry is None:
            continue
        if not isinstance(entry, dict) or type(entry.get("paused", False)) is not bool:
            raise ValueError(f"the agent control for {name} is invalid")
        if entry.get("paused"):
            stopped.append(name)
    return stopped


def pause_reason(agent, path=None, names=None):
    """Why `agent` may not start now ('' when it may): the owner's snooze, or the agent's pause under any of its
    names. Absent files mean no pause; a control that exists but cannot be read refuses (uncertainty never
    cancels a pause). The same files `nightshift run` reads (policy_check), read here so no executor skips them."""
    from execution_controls import globally_paused, read_policy
    tr = _tr()
    policy = Path(path) if path is not None else tr.POLICIES
    try:
        resolved = names if names is not None else tr.agent_names(agent)
        snoozed, until = globally_paused(read_policy(policy))
        stopped = _paused_names(_read_agent_control(policy.parent), resolved)
    except Exception as err:  # PolicyError, OSError, ValueError: never permission to run
        return f"the pause control cannot be read ({type(err).__name__}: {err})"[:300]
    if snoozed:
        return f"paused by the owner until {until or 'resumed'}"
    return f"paused by the owner ({', '.join(stopped)}) until resumed" if stopped else ""


def committed(space, name):
    """The committed copy of a carried control (the remote's main after the sync, else HEAD), never the working
    tree: an edit on disk by an agent un-pausing itself does not count (review of PR 508). Not a checkout: the
    file on disk. None when there is no copy."""
    tr = _tr()
    space = Path(space)
    if not (space / ".git").exists():
        f = space / tr.CARRIED / name
        return f.read_bytes() if f.exists() else None
    for ref in ("origin/main", "HEAD"):
        if tr.git(space, "rev-parse", "--verify", "-q", ref):
            shown = tr.L.git(space, "show", f"{ref}:{tr.CARRIED / name}", check=False)
            return shown.stdout.encode() if shown.returncode == 0 else None
    return None


def _eval_carried_control(agent, control, policy):
    with tempfile.TemporaryDirectory() as d:
        d = Path(d).resolve()  # the policy reader refuses a path through a symlink
        (d / "agent-control.json").write_bytes(control)
        if policy is not None:
            (d / "policies.yaml").write_bytes(policy)
        return _tr().pause_reason(agent, d / "policies.yaml")


def _require_controls_error(spaces, found):
    import actor_identity
    if not found:
        return (f"the owner's controls are not here: no {_tr().CARRIED}/agent-control.json committed in a space "
                "that synced: " + ", ".join(map(str, spaces)))[:300]
    if not Path(actor_identity.PRINCIPALS).exists():
        return "the owner's controls are not here: no roster, so the agent's other names cannot be checked"
    return ""


def owners_pause(agent, spaces, require=False):
    """Why `agent` may not start: this machine's own controls, then the owner's controls carried into `spaces`
    (the run's spaces that synced; owner, 14 December: the pause reaches every pod). `require` (an agent pod,
    after the sync): no carried copy, or no roster to read the agent's other names, is a refusal."""
    tr = _tr()
    why = tr.pause_reason(agent)
    if why:
        return why
    found = 0
    for space in spaces:
        control = tr.committed(space, "agent-control.json")
        if control is None:
            continue
        found += 1
        why = _eval_carried_control(agent, control, tr.committed(space, "policies.yaml"))
        if why:
            return why
    return _require_controls_error(spaces, found) if require else ""


# --- the main-branch escape check ---------------------------------------------------------

def _escaped_in_range(space, token, base, ref, me):
    tr = _tr()
    made = tr.git(space, "log", "--format=%H %ce", f"{base}..{ref}")
    if made is None or tr.git(space, "merge-base", "--is-ancestor", base, ref) is None:
        return ["history rewritten on main"]
    found = []
    for line in made.splitlines():
        sha, _, email = line.partition(" ")
        if not me or email == me[1]:
            found.extend(p for p in tr.changed(space, sha) if not tr.added_here(space, token, sha, p))
    return list(dict.fromkeys(found))


def escaped(space, token):
    """What was committed here since `token` that the machine's own sync does not explain: a branch switch, rewritten
    history, or a path in a commit this machine made. The sync commits and pulls every few minutes while a task runs
    (6 December), so another machine's commits pass, and so do lines this machine's own writers added."""
    if not token:
        return []
    tr = _tr()
    out = []
    branch = tr.git(space, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != token["branch"]:
        out.append(f"switched branch to {branch}")
    me = re.search(r"<(.*)>", tr.git(space, "var", "GIT_COMMITTER_IDENT") or "")
    for base, ref in ((token["main"], tr.main_ref(space)), (token["head"], "HEAD")):
        for item in _escaped_in_range(space, token, base, ref, me):
            if item not in out:
                out.append(item)
    return out


def _append_only_diff(space, sha, path):
    raw = _tr().git(space, "diff-tree", "--root", "-r", "-m", "--no-commit-id", "--numstat", sha, "--", path) or ""
    stat = raw.splitlines()
    return bool(stat) and all(x.split("\t")[1] == "0" for x in stat)


def _own_writer_path(token, path):
    tr = _tr()
    m = re.fullmatch(r"ledger/([^/]+)\.jsonl|log/([^/]+)/[^/]+\.jsonl", path)
    who = (m[1] or m[2]) if m else None
    runner = token["writer"]
    if not who or token["is_person"](tr.L.actor(who)):
        return False
    if who == runner:
        return True
    same_host = who.partition("@")[2] == runner.partition("@")[2]
    return same_host and token["same_agent"](tr.L.actor(who), tr.L.actor(runner))


def added_here(space, token, sha, path):
    """Lines only added, to the inbox, the telemetry, or the ledger and log of the runner's own agent on
    this machine. Never a person's or another agent's file: that is how an approval is forged (re-review N4)."""
    tr = _tr()
    if not token.get("writer"):
        return False
    if path == "org/nightshift.org":  # the runner's own printed view: nothing reads tasks from it
        return True
    if path in tr.CARRIED_PATHS:  # the owner's controls, published on this machine: the publisher's commit only
        import owner_controls
        return (tr.git(space, "log", "-1", "--format=%s", sha) or "") == owner_controls.MESSAGE
    if not _append_only_diff(space, sha, path):
        return False
    if path == "org/inbox.org" or path.startswith(".datacore/telemetry/"):
        return True
    return _own_writer_path(token, path)
