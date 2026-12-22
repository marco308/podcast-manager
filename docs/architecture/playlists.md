# Playlists and how they are built

The build is three modules in `app/services`: `playlist_builder.py` runs it, `episode_fetch.py` reads the episodes and `playlist_ordering.py` puts them in order.

## Assignments

Playlists and podcasts are many-to-many via `playlist_podcasts` (see `models/playlist_podcast.py`). The assignment row is where "what this show contributes to this playlist" lives ([design](../design/assignment-rules.md), issue #249):

- `position` — per-playlist ordering, used when the playlist's `arrangement` is `by_position`. `PUT /playlists/{id}/podcasts/reorder` must list every assigned podcast exactly once (400 otherwise), since a partial or repeated list would leave two rows on one position
- `episode_limit` — `0` = all unplayed, `n` = at most n, `NULL` = inherit the playlist default
- `pick_from` — `newest` / `oldest`, `NULL` = inherit (sequential hint, then playlist default)

The web form saves the whole list in one request, `PUT /playlists/{id}/podcasts`. It either all applies or none of it does, and an assigned podcast the form never showed is kept, at the end (issues #431 and #441).

`services/assignment_rules.py::resolve_rule` is the single resolver used by both the builder and the API; the API returns the resolved `rule` and the raw `override` on every row so the UI shows exactly what the next build does. `PATCH /playlists/{id}/podcasts/{podcast_id}` sets or clears overrides (present-and-null clears, absent leaves alone via `model_fields_set`).

## Defaults and order

`default_episode_limit`, `default_pick_from` are inherited by assignments without an override.

`arrangement` is `by_position` (concatenate groups in assignment order) or `by_date` (merge by release date in `date_direction`).

In a `by_date` / `newest_first` playlist, a show whose rule resolved to `oldest` keeps the slots it won in the merge but fills them oldest-first, so a serial is never played out of order (`playlist_ordering.assemble`, the slot refill from issue #146). `newest` is only a preference and follows the playlist direction.

A third arrangement, `shuffle`, interleaves shows at random on every rebuild but never reorders episodes within a show (each keeps its rule's order); `date_direction` is ignored.

## Reading episodes

`episode_fetch.fetch_episodes` reads only as much of a show as its rule needs.

Spotify lists most shows newest-first but some (serials, typically) oldest-first, unannounced; `listed_oldest_first` reads the direction off the first page, and the fetch always returns newest-first, because within a show that order is the only tie-break between same-day episodes (Bear Hunt's Ep 1 and Ep 2).

A limited rule whose episodes sit at the head of the listing walks pages from offset 0 and stops once it has enough unplayed; one whose episodes sit at the far end (`oldest` on a newest-first show, `newest` on an oldest-first one) reads `total` from the first page and walks backwards from the tail (if a tail page comes back empty, `total` overstated the catalogue — e.g. episodes not available in the market — and it falls back to a forward walk; nothing at all raises `EpisodeFetchError`, so the show is reported as failed rather than silently contributing nothing); an unlimited rule reads up to `MAX_EPISODES_PER_SHOW`.

`podcast.unplayed_episodes` is only written when the walk saw the whole catalogue, together with `unplayed_counted_at`; limited rules never refresh it, so both UIs show the count's age and grey it out after 7 days, and there is deliberately no sorter on it (issue #241) — a dedicated counting job was rejected as API budget spent on a number no build reads.

It is `NULL` ("not counted") until then; `POST /podcasts/sync` never writes it and makes no per-show episode calls (issue #155).

## Sleep playlists

Sleep playlists (`playlists.kind = sleep`, issue #331, [design](../design/sleep-playlists.md)) are built from episodes already heard: playable and `fully_played`, or in the `sleep_episodes` ledger.

Falling asleep to a finished episode makes Spotify report it as partially played again, so every episode a sleep build writes is recorded there; sleep builds keep treating ledger episodes as heard and standard builds skip them (`episode_fetch.episode_filter`). Only sleep-served episodes are recorded, so marking any other episode unplayed still works.

The cleanup job never touches a sleep playlist (`cleanup._cleanup_candidates`).

`pick_from = random` (a fresh sample every rebuild, reading the whole catalogue) is sleep-only — the API 422s it on a standard playlist — and a sleep playlist ignores the `is_sequential` hint.

Creating a sleep playlist, or switching one to sleep, fills any setting the request didn't send with shuffle / random / 10; switching back turns a `random` default into `newest` and clears `random` overrides.

## Disabled playlists

One rule, enforced in the backend (issue #239): a disabled playlist is **never written to on Spotify**. The daily rebuild and `update_all_playlists` filter it out, the cleanup job skips it, `update_playlist` gates on it before any Spotify call and again right before the write (issue #435), and `POST /playlists/{id}/run` refuses it with a 409. Both UIs disable Run and say so. Its Spotify playlist keeps whatever it last had until it is re-enabled.

## The linked Spotify playlist

An empty `spotify_playlist_id` means one is created on the first run.

Linking an existing playlist goes through `_check_spotify_playlist_link` in `routers/playlists.py`: the user must own it (`GET /playlists/{id}` owner vs `User.spotify_id`) and it can't already be linked to another managed playlist, because every rebuild fully replaces its contents.

The form picks from `GET /api/playlists/spotify-playlists` (owned playlists only) rather than taking a free-text ID (issue #245).

`PATCH` follows the override convention — present-and-null unlinks (the Spotify playlist is left in place), absent leaves the link alone. It is the only `PlaylistUpdate` field where null means anything: a null on any other field is a 422 (`PLAYLIST_UPDATE_NULLABLE`, issue #310), not a silent no-op.

The pre-check is racy on its own, so `uq_playlists_user_spotify_playlist` (migration 016) is the real guarantee and `_commit_playlist` turns its `IntegrityError` into a 409. A `PATCH` that changes both link and name flushes the link first (`_flush_playlist_link`), so a lost race is a 409 before the Spotify rename, not after.

The picker stops at 20 pages (1000 playlists) and says so with `truncated: true`.

Listing and checking private playlists needs the `playlist-read-private` scope, added in #245 — tokens issued before that need a fresh login.

`DELETE /playlists/{id}?remove_from_spotify=true` unfollows (= deletes) the Spotify playlist before removing the row; without it the Spotify playlist is left orphaned.

Either way the delete holds `playlist_write_lock` (409 if a rebuild keeps it), so a rebuild can't be creating the Spotify playlist for a row being deleted.

A rename via `PATCH` is pushed to Spotify first (`PUT /playlists/{id}`), and so is the current name when a `PATCH` links a different Spotify playlist (issue #313); a Spotify failure saves nothing (502), a Spotify 404 makes the change locally only.

## Last result

Added in migration `022_run_history` (issue #246): `playlists.last_run_status` (`success` / `partial` / `failed`), `last_run_error` (client-safe, built from the exception type and HTTP status by `describe_build_failure`, never its text) and `last_run_at`, written by `PlaylistBuilder.update_playlist` for every build, scheduled or manual, and returned in `PlaylistResponse` (additive, all nullable).

A skipped (disabled) playlist keeps its previous result. `last_updated_at` still means "last written to Spotify".

## Why there is no weekend-only setting

The setting existed until issue #238 and only froze a playlist Monday to Thursday; since every rebuild is a full replace from unplayed state, Friday's playlist came out the same either way. It was removed rather than renamed.
