"""Task execution lifecycle, batch orchestration, and run records for taskrun."""
import uuid
from pathlib import Path

from taskrun_ops import facade as _tr


def _claim_rejection(now_, writer, agent, today, overnight):
    tr = _tr()
    if now_["holder"] != writer:
        return "taken", False
    if not (tr.is_mine(now_, agent, overnight) and tr.free({**now_, "holder": None}, today)):
        return "taken", True
    if tr.human_only_reason(str(now_.get("title")), str(now_.get("body") or "")) or tr.fixes_itself(now_, agent):
        return "refused", True
    return None, False


def _claim_and_lease(space, led, tid, writer, agent, today, overnight, timeout, online=False, lease_authority=None):
    """Verify claimed task eligibility, coordinate remote claim lock, and acquire publication lease."""
    import result_publish
    import taskrun_guards

    now_ = _tr().L.state_of(space)[0][tid]
    rejected, should_release = _claim_rejection(now_, writer, agent, today, overnight)
    if rejected is not None:
        if should_release:
            led.release(tid)
        return None, rejected
    if not taskrun_guards.claim_remote_lock(space, tid, now_, writer, online):
        led.release(tid)
        return None, "taken"
    auth = lease_authority if lease_authority is not None else result_publish.LeaseAuthority(space)
    lease = auth.acquire(tid, holder=writer, ttl=max(float(timeout) * 2.0, 120.0))
    if lease is None:
        led.release(tid)
        return None, "taken"
    return lease, None


def _publish_result(space, task, lease, output, lease_authority=None):
    """Publish saved task result at the storage boundary under the worker's fencing token."""
    import result_publish

    auth = lease_authority if lease_authority is not None else result_publish.LeaseAuthority(space)
    dest = _tr().prop(task, "result_path") or auth.default_result_path(task["id"])
    return auth.publish_text(
        task["id"], dest, str(output), holder=lease.holder, fencing_token=lease.fencing_token
    )


def _finish_task(space, task, led, tid, lease, output, timeout, out, hold, before_files, lease_authority=None):
    """Run acceptance check, publish result under fencing lease, commit deliverables, and update ledger."""
    import result_publish
    import taskrun_guards

    tr = _tr()
    passed, why = tr.check(space, task["check"], timeout) if task.get("check") else (True, "")
    if passed:
        try:
            out["result_path"] = str(tr._publish_result(space, task, lease, output, lease_authority=lease_authority))
        except result_publish.FencedPublishError as err:
            return hold(f"publication lease fenced: {err.reason}"), False
        taskrun_guards.record_and_commit_artifacts(space, task, before_files, out, tr.prop)
        led.set(tid, state="REVIEW", attempt=None)
        led.release(tid)
        return {**out, "outcome": "review"}, False
    failures = int(task.get("failures") or 0) + 1
    fields = {"attempt": None, "failures": failures}
    if failures >= tr.MAX_FAILURES:
        fields.update(state="WAITING", waiting_for=f"a person: the check failed {failures} times ({why})")
    led.set(tid, **fields)
    led.release(tid)
    return {**out, "outcome": "failed", "why": why}, False


def _classify_nonfinish(outcome, output, led, tid, out, hold, run_id=""):
    tr = _tr()
    if outcome == "auth_failed":
        led.release(tid)
        return {**out, "outcome": "failed", "why": f"login failure: {str(output)[:300]}"}, "login"
    if outcome == "limit":
        if tr.claim_backoff._parse_reset_at(str(output)):
            led.set(tid, attempt=f"quota-reset:{run_id}")
        return hold(f"usage limit: {str(output)[:300]}"), True
    return hold(f"outcome unknown: {str(output)[:300]}"), False


def _execute_marked(space, tid, run_id, lease, execute, plan_only, timeout, task):
    tr = _tr()
    lease_ctx = {"holder": lease.holder, "fencing_token": lease.fencing_token, "expires_at": lease.expires_at}
    try:
        with tr.marked(f"{run_id}/{tid}") as left:
            outcome, output = execute(
                {**task, "attempt": run_id, "space": str(space), "publication_lease": lease_ctx},
                plan_only, timeout,
            )
    except Exception as err:  # the process died, the executor raised: effects may have happened
        outcome, output = "unknown", f"{type(err).__name__}: {err}"
    return outcome, output, left


def _save_plan(led, tid, task, output, out):
    repeat_note = (" (approving one occurrence of a repeating task approves the ones after it)"
                   if task.get("series") else "")
    led.set(tid, state="WAITING", attempt=None, plan=str(output)[:4000],
            waiting_for="approval: a person sets APPROVED_BY or assigns it to the agent, then NEXT" + repeat_note)
    led.release(tid)
    return {**out, "outcome": "plan"}, False


def _settle_task(space, task, led, tid, lease, outcome, output, plan_only, moved,
                 timeout, out, run_id, before_files, lease_authority):
    tr = _tr()

    def hold(why):
        led.release(tid)  # the attempt stays set: the query skips it until a person clears it
        return {**out, "outcome": "held", "why": why}

    if moved:
        msg = "commits on main, on HEAD or a branch switch, outside the ledger: " + ", ".join(moved[:5])
        return {**hold(msg), "escaped": moved}, False
    if outcome != "finished":
        return tr._classify_nonfinish(outcome, output, led, tid, out, hold, run_id)
    if plan_only:
        return _save_plan(led, tid, task, output, out)
    return tr._finish_task(
        space, task, led, tid, lease, output, timeout, out, hold, before_files, lease_authority=lease_authority,
    )


def one(space, task, writer, run_id, execute, is_person, timeout, guard, escaped, before_claim, today,
        overnight=True, online=False, lease_authority=None):
    """Run one task. Returns (what happened, stop the run?). Ownership and the cap-table refusal are read again
    after the claim: the sync pulls changes in while earlier tasks run (independent review, 13 December)."""
    tr = _tr()
    tid, led, agent = task["id"], tr.L.Ledger(space, writer), tr.L.actor(writer)
    out = {"task": tid, "space": str(space), "title": task["title"]}
    if before_claim:
        before_claim(space)
    led.claim(tid)
    lease, rejected = tr._claim_and_lease(
        space, led, tid, writer, agent, today, overnight, timeout, online=online, lease_authority=lease_authority,
    )
    if rejected is not None:
        return {**out, "outcome": rejected}, False
    out["fencing_token"] = lease.fencing_token
    events = tr.L.load(space)[0]
    task = tr.L.fold(events)[0][tid]
    out["title"] = task["title"]
    plan_only = not tr.approved(events, tid, is_person, agent, writer)
    token = guard(space)
    if token:
        token.update(writer=writer, is_person=is_person, same_agent=tr.same_agent)
    import taskrun_guards

    before_files = taskrun_guards.snapshot_workspace(space)
    led.set(tid, attempt=run_id)  # recorded before the work: a crash from here on leaves it held
    outcome, output, left = _execute_marked(space, tid, run_id, lease, execute, plan_only, timeout, task)
    if left:
        out["left_running_stopped"] = left
    out["plan_only"] = plan_only
    out["output"] = str(output)[-2000:]  # the agent's answer, its end kept: that is where it names its files
    moved = escaped(space, token)
    return _settle_task(
        space, task, led, tid, lease, outcome, output, plan_only, moved,
        timeout, out, run_id, before_files, lease_authority,
    )


# --- run records & batch execution ---------------------------------------------------

def _space_bucket_activity(rec, where, here, ids) -> bool:
    if any(t.get("space") == here for t in rec["tasks"]):
        return True
    for bucket in ("adopted", "plan_only", "refused", "deferred"):
        if any(where.get(i) == here for i in rec[bucket]):
            return True
    return any(i in ids or where.get(i) == here for i in rec["released"])


def _space_has_activity(rec, where, here, ids, problems) -> bool:
    flags = (rec["stopped"], here in rec["sat_out"], here in rec["not_synced"], problems)
    return any(flags) or _tr()._space_bucket_activity(rec, where, here, ids)


def _space_run_payload(rec, where, here, ids, problems) -> dict:
    buckets = {k: [i for i in rec[k] if where.get(i) == here] for k in ("adopted", "plan_only", "refused", "deferred")}
    return {
        "run": rec["run"], "started": rec["started"], "finished": rec["finished"], "stopped": rec["stopped"],
        "sat_out": here in rec["sat_out"], "why_sat_out": rec["why_sat_out"].get(here),
        "not_synced": here in rec["not_synced"], "problems": problems,
        "tasks": [t for t in rec["tasks"] if t.get("space") == here],
        **buckets,
        "released": [i for i in rec["released"] if i in ids or where.get(i) == here],
    }


def _write_space_record(space, writer, rec, where) -> None:
    tr = _tr()
    here = str(space)
    try:
        problems, ids = (tr.L.state_of(space)[1], set(tr.L.state_of(space)[0])) if space.exists() else ([], set())
    except Exception as err:
        problems, ids = [f"{type(err).__name__}: {err}"], set()
    if tr._space_has_activity(rec, where, here, ids, problems):
        tr.L.Log(space, writer).write("run", tr._space_run_payload(rec, where, here, ids, problems))


def _run_batch(batch, live, writer, agent, rec, dirty, where, paused, execute, is_person, timeout,
               guard, escaped, before_claim, today, overnight, online, lease_authority_factory=None):
    import taskrun_guards

    tr = _tr()
    gate = taskrun_guards.ResilienceGate()
    for idx, (space, task) in enumerate(batch):
        if space in dirty:
            continue
        why = paused(agent) or taskrun_guards.budget_exceeded(live, agent, today)
        if why:
            rec["stopped"] = why
            taskrun_guards.defer_remaining(rec, batch, idx)
            break
        if not gate.admit(task):
            rec.setdefault("deferred", []).append(task["id"])
            continue
        try:
            auth = lease_authority_factory(space) if lease_authority_factory else None
            result, stop = tr.one_locked(space, task, writer, rec["run"], execute, is_person, timeout,
                                         guard, escaped, before_claim, today, overnight, online=online,
                                         lease_authority=auth)
        except Exception as err:
            result, stop = {"task": task["id"], "space": str(space), "title": task["title"],
                            "outcome": "error", "why": f"{type(err).__name__}: {err}"}, False
        gate.observe(result, stop)
        taskrun_guards.record_outcome(rec, dirty, where, space, task, result, stop, agent,
                                      tr.now, tr.held_marker, tr.claim_backoff)
        if stop:
            taskrun_guards.defer_remaining(rec, batch, idx + 1)
            taskrun_guards.handle_stop(rec, agent, result, stop, tr.claim_backoff)
            break


# --- run lifecycle stages ------------------------------------------------------------

def _new_run_record():
    return {
        "run": f"run-{uuid.uuid4().hex[:12]}", "started": _tr().now(),
        "tasks": [], "adopted": [], "plan_only": [], "sat_out": [], "why_sat_out": {},
        "not_synced": [], "refused": [], "released": [], "deferred": [], "stopped": None,
    }


def _dedupe_spaces(spaces, rec):
    tr = _tr()
    seen, unique = {}, []
    for space in spaces:  # one checkout per repository: the second is left untouched, not even a record in it
        repo = tr.repository(space)
        if repo in seen:
            rec["sat_out"].append(str(space))
            rec["why_sat_out"][str(space)] = f"another checkout of the same repository is in this run: {seen[repo]}"
        else:
            seen[repo] = str(space)
            unique.append(space)
    return unique


def _preflight_stop(agent, paused_fn):
    why = paused_fn(agent)
    if why:
        return why
    blocked, wait = _tr().claim_backoff.status(agent)
    return f"waiting after a usage limit or a login failure: {wait}" if blocked else ""


def _acquire_run_lock(writer, spaces, rec):
    tr = _tr()
    try:
        lock = tr.one_run(writer)
        lock.__enter__()
        return lock
    except BlockingIOError as err:
        rec["stopped"] = str(err)
        with tr.refusals_path(writer).open("a") as h:
            h.write(f"{tr.now()} {rec['run']} {', '.join(map(str, spaces))}: {err}\n")
        return None


def _sync_spaces(spaces, sync_fn, online, rec):
    import taskrun_guards

    tr = _tr()
    live = []
    for space in spaces:
        try:
            why = taskrun_guards.space_fault(space, tr.git, tr.held_marker, tr.safe_to_sync, online)
            ok = not why and sync_fn(space)
        except Exception as err:  # a space that cannot sync sits out; the others run
            ok, why = False, f"sync failed: {type(err).__name__}: {err}"
        if ok:
            live.append(space)
        else:
            rec["sat_out"].append(str(space))
            rec["why_sat_out"][str(space)] = why or "sync failed"
    return live


def _prepare_live_spaces(live, writer, agent, today, overnight, is_person, rec, where):
    import taskrun_guards

    tr = _tr()
    helpers = (tr.readable, tr.free, tr.is_mine, tr.tags_of, tr.prop, tr.approved, tr.human_only_reason, tr.fixes_itself)
    for space in live:
        before_rel = len(rec["released"])
        tr.release_left_over(space, writer, rec)
        where.update({tid: str(space) for tid in rec["released"][before_rel:]})
        if not rec["stopped"]:
            tr._release_quota_holds(space, writer, agent, overnight)
            refused = []
            taskrun_guards.bounce_missing_acceptance(space, writer, agent, today, overnight, is_person, refused, helpers)
            rec["refused"] += refused
            where.update({tid: str(space) for tid in refused})


def _adopt_for_space(space, writer, agent, today, overnight, is_person, limit, rec, where):
    tr = _tr()
    state, events = tr.L.state_of(space)[0], tr.L.load(space)[0]
    mine = [t for t in tr.readable(state, []) if tr.is_mine(t, agent, overnight) and t["state"] in tr.OPEN]
    refused = []
    for t in tr.adoptable(state, events, today, is_person, refused)[:max(limit - len(mine), 0)]:
        tr.L.Ledger(space, writer).set(t["id"], assignee=agent)
        rec["adopted"].append(t["id"])
        where[t["id"]] = str(space)
    rec["refused"] += refused
    where.update({tid: str(space) for tid in refused})


def _collect_picked(live, agent, today, overnight, rec, where):
    tr = _tr()
    picked = []
    for space in live:
        refused = []
        picked += [(space, t) for t in tr.query(tr.L.state_of(space)[0], agent, today, refused, overnight)]
        rec["refused"] += refused
        where.update({tid: str(space) for tid in refused})
    return picked


def _refresh_views(live, agent, today, overnight, rec, where):
    tr = _tr()
    for space in live:
        if (space / "org" / "nightshift.org").exists() or tr._space_has_activity(rec, where, str(space), set(), []):
            tr.print_view(space, agent, today, overnight)


def _write_run_records(spaces, writer, rec, where):
    tr = _tr()
    rec["plan_only"].sort()
    rec["finished"] = tr.now()
    idle_stop = str(rec["stopped"] or "").startswith(("paused by the owner", tr.MORNING_BUSY))
    if idle_stop and not rec["tasks"] and not rec["adopted"] and not rec["released"]:
        return  # a paused pod's run did nothing: no record to commit every 15 minutes (review of PR 508)
    for space in spaces:  # one record per active space (SYN-12); no empty bookkeeping on idle spaces
        tr._write_space_record(space, writer, rec, where)


def _finalize_records(spaces, live, dirty, online, writer, rec, where):
    tr = _tr()
    for space in live:
        why = "held for a person" if space in dirty else tr.safe_to_sync(space, online)
        if why:
            rec["not_synced"].append(str(space))
            rec["why_sat_out"].setdefault(str(space), why)
    _write_run_records(spaces, writer, rec, where)


def _post_sync(live, rec, sync_fn):
    for space in live:
        if str(space) in rec["not_synced"]:  # never push what a person has not seen
            continue
        try:
            sync_fn(space)
        except Exception:
            pass


def _execute_live_phase(ctx, rec, live, where, dirty):
    import taskrun_guards

    tr = _tr()
    live.extend(_sync_spaces(ctx["spaces"], ctx["sync"], ctx["online"], rec))
    ctx["synced"].extend(live)
    ctx["after_sync"].append(True)
    why = ctx["paused"](ctx["agent"])  # read again: the sync may have brought the owner's pause (or its absence)
    if why:
        rec["stopped"] = why
    _prepare_live_spaces(live, ctx["writer"], ctx["agent"], ctx["today"], ctx["overnight"], ctx["is_person"], rec, where)
    if ctx["overnight"] and not rec["stopped"]:
        for space in live:
            _adopt_for_space(space, ctx["writer"], ctx["agent"], ctx["today"], ctx["overnight"],
                             ctx["is_person"], ctx["limit"], rec, where)
    picked = _collect_picked(live, ctx["agent"], ctx["today"], ctx["overnight"], rec, where)
    if not rec["stopped"]:
        picked = taskrun_guards.filter_by_intents(picked, tr.tags_of, rec["refused"], where)
        picked = taskrun_guards.filter_by_lanes(picked, ctx["agent"], ctx["writer"], tr.tags_of, rec, where)
        batch = taskrun_guards.prioritize(picked, tr.PRIORITY)[:ctx["limit"]]
        where.update({t["id"]: str(sp) for sp, t in batch})
        tr._run_batch(batch, ctx["spaces"], ctx["writer"], ctx["agent"], rec, dirty, where, ctx["paused"],
                      ctx["execute"], ctx["is_person"], ctx["timeout"], ctx["guard"], ctx["escaped"],
                      ctx["before_claim"], ctx["today"], ctx["overnight"], ctx["online"],
                      lease_authority_factory=ctx["lease_authority_factory"])
    _refresh_views(live, ctx["agent"], ctx["today"], ctx["overnight"], rec, where)


def _make_pause_fn(paused, morning, synced, after_sync, require_controls):
    tr = _tr()
    owner_paused = paused or (lambda a: tr.owners_pause(a, synced, require_controls and bool(after_sync)))
    morning_fn = morning or (lambda: tr.morning_busy(tr.MORNING_RUN, lock=tr.MORNING_LOCK))
    return lambda a: owner_paused(a) or morning_fn()


def _default_sync(writer):
    def _sync(space):
        res = _tr().L.cycle(space, writer=writer)
        return not (res["refused"] or res["problems"])
    return _sync


def _build_run_ctx(spaces, writer, execute, limit, people, today, timeout, sync, guard, escaped,
                   before_claim, online, paused, overnight, require_controls, morning, lease_authority_factory):
    tr = _tr()
    synced, after_sync = [], []
    return {
        "agent": tr.L.actor(writer), "writer": writer, "execute": execute, "limit": limit,
        "spaces": list(dict.fromkeys(Path(s) for s in spaces)),
        "today": today or tr.now()[:10], "timeout": timeout,
        "sync": sync or _default_sync(writer),
        "guard": tr.guard if guard is None else guard,
        "escaped": tr.escaped if escaped is None else escaped,
        "before_claim": before_claim, "online": online, "overnight": overnight,
        "is_person": tr.safe(people or tr.roster()),
        "paused": _make_pause_fn(paused, morning, synced, after_sync, require_controls),
        "synced": synced, "after_sync": after_sync,
        "lease_authority_factory": lease_authority_factory,
    }


def run(spaces, writer, execute, limit=20, people=None, today=None, timeout=1800,
        sync=None, guard=None, escaped=None, before_claim=None, online=True, paused=None, overnight=True,
        require_controls=False, morning=None, lease_authority_factory=None):
    """One run over `spaces`. Returns the whole run; each space's log gets the record of its own tasks.
    `overnight`: this is the overnight agent, which also takes on unassigned work and the old runner's tasks.
    `paused(agent)` says why nothing may start ('' when it may); asked before the run and before every task.
    `morning()` likewise: why nothing may start while the morning briefing runs on this machine."""
    tr = _tr()
    ctx = _build_run_ctx(spaces, writer, execute, limit, people, today, timeout, sync, guard, escaped,
                         before_claim, online, paused, overnight, require_controls, morning, lease_authority_factory)
    rec = _new_run_record()
    ctx["spaces"] = _dedupe_spaces(ctx["spaces"], rec)
    why = _preflight_stop(ctx["agent"], ctx["paused"])
    if why:  # nothing starts: no claim, no sync, no record (the same as `nightshift run` when paused)
        rec["stopped"] = why
        return rec
    if tr.claim_backoff.probing(ctx["agent"]):  # the quiet interval is over: one task probes, not a batch
        ctx["limit"] = 1
    lock = _acquire_run_lock(writer, ctx["spaces"], rec)
    if lock is None:
        return rec
    import taskrun_guards
    live, where, dirty = [], {}, set()
    try:
        with taskrun_guards.runner_actor(ctx["agent"]):
            try:
                _execute_live_phase(ctx, rec, live, where, dirty)
            finally:
                _finalize_records(ctx["spaces"], live, dirty, online, writer, rec, where)
            _post_sync(live, rec, ctx["sync"])
    finally:
        lock.__exit__(None, None, None)
    return rec
