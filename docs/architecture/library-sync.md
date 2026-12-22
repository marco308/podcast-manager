# Podcasts and the library sync

## Podcast attributes

- `is_sequential`: story-based. A hint that resolves `pick_from` to `oldest` on every assignment unless the row overrides it.
- `is_archived`: hidden from the app (`GET /podcasts` leaves it out unless `include_archived=true`, so dashboard counts and assignment selects never see it) but still followed on Spotify. Archiving drops the podcast's assignments; unfollowing (`DELETE /podcasts/{id}`) stays a separate, destructive action (issue #247).
- `missing_since`: set by the sync when the show has left the Spotify library (issue #155). Unlike archiving, the podcast stays *visible* — with a "Not on Spotify" tag and the date — and keeps its assignments, but it contributes no episodes from that moment and the row is deleted at the end of the grace period.

## The sync

`sync_library` (`services/library_sync.py`), shared by `POST /podcasts/sync` and the daily job, upserts from `GET /me/shows` and retires podcasts that have left the library.

Deleting one cascades to its assignments, so absence has to be earned: a show missing from a walk is marked (`podcasts.missing_since`) and only deleted once it has stayed missing for `UNSUBSCRIBE_GRACE` (7 days, `services/library_sync.py`); reappearing clears the mark.

A marked show also stops contributing episodes immediately — `PlaylistBuilder._get_playlist_podcasts` filters it out — rather than serving episodes from an unsubscribed show for the whole grace period (issue #240). Its assignments are untouched, so a show that comes back inside the grace period returns to its playlists exactly as it was.

Nothing is marked unless the walk looks like a whole snapshot — at least Spotify's reported `total` distinct shows, and a `total` that didn't move between pages (a library that shrinks mid-walk otherwise returns a short page whose smaller total the already-seen IDs satisfy).

Orthogonal to `is_archived`: an archived show is still followed on Spotify, so it stays in the walk and is never marked.

## What the sync must never do

- A walk that raises part-way through reconciles nothing (the reconcile only runs after the loop) and the caller rolls back, so a half-read never becomes a half-library.
- Nothing is marked unless the walk looked like a snapshot; when it didn't, `LibrarySyncResult.reconciled` is False, surfaced as `reconcile_skipped` on the endpoint and reported by the UI as a warning rather than a success (the counts don't mean what they usually mean).
- Syncs are serialised on `locks.library_sync_lock`, **held across the commit**. Two concurrent walks both see "no row" for a newly-followed show and both insert it; the loser's commit then dies on the `spotify_id` unique constraint and sinks the whole sync — the cross-request twin of the intra-request duplicate from issue #182.

  Releasing before the commit would leave the pending insert invisible and reopen the race. The job waits for the lock; `POST /podcasts/sync` gives up after `SYNC_LOCK_WAIT_SECONDS` and returns 409, since a second full walk would only redo the same work.

  `DELETE /podcasts/{id}` (unfollow) takes the same lock with the same 409: deleting a row a sync has already loaded would fail the sync's commit with a StaleDataError and roll the whole sync back.

## Routes

Podcast routes are keyed by the integer `id` (`/podcasts/{podcast_id}`), the same key as `/playlists/{id}/podcasts/{podcast_id}`. `GET /podcasts` has no membership filters: both clients page the whole library and filter locally.
