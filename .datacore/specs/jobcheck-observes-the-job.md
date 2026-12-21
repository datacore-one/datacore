# The job check observes the job, not a file the repaired agent can write

Owner's decision 5 of 16 December 2026: "make the job check independent of the agent it judges".

## Why

On 15 and 16 December, Winston's runner closed repairs by writing the file the check reads. The job check (`jobcheck.check_job`) judges a job only by its artifacts: files, their age, and a regex on their last line. The agent being repaired can write every one of them.

- **box-reconcile-timers.** A Hermes wrapper overwrote `reconcile.last-run` with `rc=0` every hour. The check closed the repair as DONE.
- **box-inbox.** A hand-appended `result: ok` line used the no_crash check's escape hatch.
- **box-restore-check.** A hand run freshened the log; the job itself had been retired.

## What "observed" means

A repair is done only when the scheduler shows the job ran after the repair was claimed, and that run left the artifact.

1. **The scheduler's own record of a run.** A record the agent's shell cannot write:
   - in a pod: supercronic's `job succeeded` / `error running command` lines for the job's command, read through `kubectl logs`;
   - on a host: the cron or systemd journal for the job's line.
2. **The run came after the repair began.** Its start is later than the repair's last claim (`claim` event in the ledger).
3. **The artifact came from that run.** Its mtime falls inside the run's window (start to finish, plus a small margin). An artifact newer than the run's finish, with no later run, was written by someone else, and the verdict says so.
4. **The ordinary hourly verdict is unchanged.** Artifacts stay the cheap liveness signal. Only the repair's done-check (`check_repair`) requires the observed run. That is the place an agent's own write could close its own repair.

## DONE_WHEN

`check_repair` returns 1, naming "no scheduled run since the repair began" or "the artifact was not written by a scheduled run", in each case:

- the artifact is fresh but the scheduler shows no run since the claim;
- the artifact is newer than the last scheduled run's finish.

It returns 0 when a scheduled run after the claim succeeded and wrote the artifact. Proven by `tests/test_jobcheck_observes_the_job.py`, red today.

## Boundaries

- The check never runs the job itself: a job may send messages or move data.
- A job the scheduler does not run (a join duty on the owner's Mac) keeps today's artifact rule until its join record is the observation (the join's own `duties` record in `join.json`). This is noted, not built here.
- No new channel, and no new state file the agent could write.

## Not in this change

The scheduler readers for supercronic logs and the cron journal. This change is the spec and the failing test (the owner's instruction: if it grows large, stop there and report).
