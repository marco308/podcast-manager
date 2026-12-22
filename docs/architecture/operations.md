# Database, hardening and observability

## Migrations

One linear chain, one head — `alembic upgrade head` fails outright on two, including in the Docker entrypoint. Two branches off the same parent will do that, and it has happened twice (#250/#251, then #253/#254). The fix is to relink the later-merged migration's `down_revision` onto the other head, not to leave both.

`016_playlist_spotify_link_unique` revises `017_podcast_missing_since` for that reason: its file name and revision id record when it was written, not its place in the chain, because renaming a revision id would orphan any database stamped at it.

## Foreign keys

Foreign keys are enforced on the app's connections (`PRAGMA foreign_keys=ON` in `database.py`, issue #444) and off during migrations: Alembic's batch mode drops and rebuilds tables, which would cascade. The tests enforce them everywhere too (`tests/conftest.py`).

## Production defaults

- The API docs and `openapi.json` exist only with `DEBUG`.
- SQL echo is its own `SQL_ECHO` setting and the engine always runs with `hide_parameters`.
- `SecurityHeadersMiddleware` (pure ASGI, like the write gate) adds `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and a `default-src 'none'` CSP to every response.
- `entrypoint.sh` trusts `X-Forwarded-For` only from private ranges (`FORWARDED_ALLOW_IPS` overrides).

## Logs and metrics

The code is `app/observability.py` and `app/metrics.py`.

Logs are one line per record on stdout: JSON in production, text with `DEBUG`, `LOG_FORMAT=json|text` overriding either way; every per-module logger goes through the same formatter.

Three named loggers:

- `podcast_manager.http` (one line per request: method, route *template*, status, duration_ms, request_id and, when the app sends `X-Client-Version`, client_version — never the query string or a body; it replaces uvicorn's access log, which `entrypoint.sh` turns off with `--no-access-log`),
- `podcast_manager.events` (named domain events; `sync_log_run` emits `job_run` for every SyncLog-writing run with outcome `ok|error`, job_type, sync_log id, counts and failure_code — never `details`, which carries playlist names; `old_client` marks a request that used code kept for [old app versions](../old-app-versions.md)), and
- `podcast_manager.error` (unhandled exceptions with traceback, from the global handler).

`ObservabilityMiddleware` (pure ASGI, outermost) honours a safe inbound `X-Request-ID` (`[A-Za-z0-9._:-]{1,64}`) or mints one, keeps it in a contextvar so every log line carries it, echoes it on the response, and the 500 body gains a `request_id` field.

Log ids, never contents: no tokens, cookies, emails or Spotify data.

`GET /metrics` (root, not under `/api`) serves Prometheus text from a private `CollectorRegistry`, only to `Authorization: Bearer $METRICS_TOKEN` (constant-time compare); with the token unset or wrong it is the same 404 as a missing route. `METRICS_TOKEN` comes from the environment, else the file `METRICS_TOKEN_FILE` names, else a mounted `/run/secrets/metrics_token`.

Series: `http_requests_total{method,route,status}`, `http_request_duration_seconds{method,route}`, `job_runs_total{job_type,outcome}`, `job_last_run_timestamp_seconds{job_type,outcome}` and `spotify_api_calls_total{status}` (counted in `SpotifyService._issue_request`; token exchange/refresh calls are not).

`route` is the matched template or `unmatched`, never the raw path; `route_template` reads it from FastAPI's effective route context, because since 0.15x `scope["route"].path` lacks the `include_router` prefix — `test_observability` pins `/api/playlists/{playlist_id}` so an upgrade that breaks this fails CI.
