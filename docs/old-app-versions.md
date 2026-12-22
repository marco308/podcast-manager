# Code kept for old app versions

People update the iOS app later than the server, so the backend keeps a few old behaviours for builds that still rely on them. This page lists each one and says when it can go (issue #446).

| Kept behaviour | Needed by iOS builds | Event `path` | Where |
|---|---|---|---|
| A manual run without `Prefer: respond-async` is served synchronously | 14 and older | `sync_run` | `routers/playlist_runs.py` |
| A sign-in without a `code_challenge` gets an exchange code that isn't bound to the app | 12 and older | `unbound_exchange_code` | `services/mobile_auth.py`, `routers/auth.py` |
| `PUT /jobs/schedule` accepts a single `hour` + `minute`; job status sends `schedule`, the first run time | 7 and older | `single_run_time` | `routers/jobs.py`, `jobs/status.py` |

The unbound exchange code matters most: until it goes, a sign-in from an old build has none of the protection added in #307.

## When one can go

Remove a row's code once both are true:

1. No build in its range can still be installed. A TestFlight build stops working 90 days after its upload. An App Store build never expires, so if one was released, use the log instead.
2. The log has had no `old_client` event with its `path` for 90 days.

Every use of these paths logs an event on `podcast_manager.events`:

```json
{"event": "old_client", "path": "sync_run", "logger": "podcast_manager.events"}
```

Newer builds also send `X-Client-Version: ios/<version> (<build>)`, which the access log records as `client_version`.

Going by the commit that set each build number, TestFlight copies of build 7 end on 22 December 2026 and copies of build 12 by 13 February 2027. Build 14's 90 days end on 13 February 2027 too, unless it is also released on the App Store.

When you remove one, delete its row here, its code, its tests, and the matching fallback in the iOS app.

## Already removed

| Behaviour | Last needed by |
|---|---|
| Looking up `/podcasts/{id}` by Spotify show id | builds before v1.0.0 (September 2026) |
| `is_weekend_only` in playlist responses, always false | builds before v1.0.0 (September 2026) |
