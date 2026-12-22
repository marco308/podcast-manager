# Background jobs and runs

The jobs are registered in `app/jobs/scheduler.py`, and started from the FastAPI lifespan context. The jobs live in their own modules: `schedule.py` (the scheduler instance, run times, triggers), `playlist_update.py` (library sync + rebuild), `cleanup.py`, `status.py` (`get_job_status`) and `sync_log.py` (run bookkeeping, failure codes). Tests swap the DB in every job module at once with `tests/job_patches.py::patch_job_sessions`.

## The daily job

`daily_playlist_update` runs `sync_all_libraries()` **first**, then rebuilds playlists (issue #240). The sync writes its own `library_sync` SyncLog row and its failures never abort the rebuild — a stale library beats a day with no playlist update. It runs outside `playlist_write_lock` (it only touches `podcasts`) but holds `library_sync_lock`.

`daily_playlist_update` runs at 1 to `MAX_PLAYLIST_UPDATE_TIMES` (3) times a day, still as **one job**: several times become an `OrTrigger` of `CronTrigger`s, so APScheduler's default `max_instances=1` skips a run that would overlap the previous one.

The job has `misfire_grace_time=600` and `coalesce=True` (APScheduler's default 1s grace dropped the run after a brief event-loop stall); job options survive `reschedule_job`, which only swaps the trigger.

The times are mutable at runtime via `PUT /api/jobs/schedule` (`times: [{hour, minute}]`) and persisted in `app_settings` under `playlist_update_times` (`"HH:MM,HH:MM"`) so restarts pick them up.

For old app builds that only know one time ([old app versions](../old-app-versions.md)), the endpoint still accepts `hour` + `minute`, `get_job_status` still sends `schedule` (the first time) next to `schedule_times`, and the legacy `playlist_update_hour` / `playlist_update_minute` keys are still written with the first time; `load_update_times` falls back to them when the list key is absent.

### Time zone

The run times are wall-clock times in the `TIMEZONE` setting (IANA name, default `UTC`, validated with `zoneinfo` at startup), passed to the `AsyncIOScheduler` and every `CronTrigger`, so they follow daylight saving there. `get_job_status` reports it as `schedule_timezone` and the web UI labels the times with it rather than presenting them as the browser's local time. `tzdata` is a dependency in `backend/pyproject.toml` because the slim image need not ship system zone data.

## Job status

Last-run times come from the `SyncLog` table for jobs that write it, so they survive a restart; the other interval jobs fall back to the in-memory `_last_run_times` dict in `status.py`.

`_SYNCLOG_JOB_TYPES` maps a scheduler job id to **all** the job types its run writes — `daily_playlist_update` → `("playlist_update", "library_sync")`, `remove_played_episodes` → `("cleanup",)`.

`get_job_status` dates the run from the newest step and reports the **worst** step's status, naming the failures in `last_run_failed_steps`: the UI shows one line per job, so a failed library sync under a successful rebuild would otherwise render as a clean run.

## Run history

The `sync_logs` table is the history of `playlist_update`, `library_sync`, `cleanup` and `manual_playlist_update` runs (status, details, timestamps). Consulted for "last run" (and its status) in `get_job_status()`.

Jobs write a `RUNNING` row first and finalise it last, both through `async with sync_log_run(job_type) as run:` (`jobs/sync_log.py`), which closes the row out as `FAILED` if the body raises or never calls `run.finish`; rows still `RUNNING` when the scheduler starts can only be from a process that died mid-run, so `init_scheduler` marks them `FAILED` with `failure_code="interrupted"` (issue #161).

`GET /api/jobs/runs?job_type=&limit=` (newest first, `limit` 1–100, default 20) and `GET /api/jobs/runs/{id}` expose the rows (issue #246); the web Settings page shows them as Run History.

Rows older than 90 days are pruned hourly, except each job type's newest (`prune_sync_logs`, issue #438).

`sync_logs.outcome` (JSON) holds a manual run's client-facing result, `{message, results}`, which those endpoints return as `message` / `results`. `details` is returned as recorded (it can carry raw error text: single-user, owner only).

## Manual runs

Manual runs (`POST /playlists/{id}/run` and `/run-all`, in `routers/playlist_runs.py` and `jobs/manual_run.py`, issue #242) are recorded as `manual_playlist_update` either way they are served.

**Async is opt-in** with RFC 7240's `Prefer: respond-async` header: the request takes `playlist_write_lock` (same 5s wait and 409; the disabled-playlist 409 and its under-the-lock re-check too), writes the RUNNING row and answers `202 {run_id, status: "running", message}` with `Location: /api/jobs/runs/{id}` and `Preference-Applied: respond-async`; the client polls that until `status` isn't `running`.

**Without the header the run is synchronous with the old response, exactly** — iOS build 14 and older send no header and decode it ([old app versions](../old-app-versions.md)).

The lock is handed over, never released in between: the request pushes the lock's release and the run's `sync_log_run` onto an `AsyncExitStack` that the background task owns and closes (row finalised, then lock released) on every exit path; tasks are kept in `manual_run._background_runs` so they aren't garbage-collected.

Account deletion stays safe because the background run holds `playlist_write_lock`, which `DELETE /api/auth/me` also takes (409 while busy) — the write gate alone wouldn't cover it, since the run outlives its request.

An async run can't sign the client out on unreadable credentials (the request has already answered), so it records `failure_code="credentials_unreadable"` or `"signin_expired"` and both clients sign out on seeing either; the sync path still signs out itself.

The background build uses the job's 429 `Retry-After` ceiling, not the request one, since it holds no connection. Rate limits (`3/10minutes`, `1/5minutes`) are unchanged; the lock already allows one run in flight.

The cleanup job's recency gate still counts only scheduled `playlist_update` runs.

## Runtime settings

`app_settings` is a key/value table for configuration that changes at runtime: the daily job's run times, and where the cleanup job's rotation got to.
