# Sign-in, sessions and account

Authentication is cookie-based. Session credentials never go in a URL.

## Web sign-in

1. Frontend hits `/api/auth/login`; backend redirects to Spotify with an OAuth `state` stored in a short-lived `oauth_state` cookie.
2. On callback, backend creates a `Session` row, issues two cookies:
   - `session_id` — httpOnly, Secure, SameSite=Lax
   - `csrf_token` — readable by JS (not httpOnly)
3. Axios client (`frontend/src/api/client.ts`) uses `withCredentials: true`. A request interceptor reads `csrf_token` from `document.cookie` and adds `X-CSRF-Token` header for POST/PUT/PATCH/DELETE.
4. On 401 the interceptor redirects to `/login`; on 403 CSRF failure it re-reads the cookie and retries once.
5. Cookies can be scoped cross-subdomain via `COOKIE_DOMAIN` env (e.g. `.example.com`).
6. A failed callback redirects too: to `/login?error=<code>`, or `podcastmanager://auth/callback?error=<code>` for the app (issue #436). The codes are `LoginFailed`'s in `routers/auth.py`; the clients own the wording.

## App sign-in

The iOS app does OAuth via `ASWebAuthenticationSession` and a `redirect_scheme=podcastmanager` query param; backend redirects to `podcastmanager://auth/callback?code=...` with a single-use exchange code, which the app trades for real credentials via `POST /api/auth/mobile-exchange`.

The code is PKCE-bound (issue #307): the app sends `code_challenge = BASE64URL(SHA256(code_verifier))` to `/api/auth/login` (kept in the `mobile_code_challenge` cookie until the callback, separate from the backend's own PKCE with Spotify) and the exchange must carry the matching `code_verifier`, so the callback URL alone is worth nothing. Old builds that send no challenge still get an unbound code; [old app versions](../old-app-versions.md) says when that can stop.

Session ID and CSRF token are stored in Keychain and sent as `Cookie` + `X-CSRF-Token` headers.

## Spotify tokens in routes

Every route that calls Spotify gets its client from `routers/_deps.py::spotify_client(db, user_id)` — a `TokenManager.get_token()` token, with the manager's `force_refresh` as the client's `on_unauthorized`, so every call recovers from a 401 (issue #434).

`SpotifyService` hands the callback the token that got the 401 and keeps the new one on the instance; `force_refresh` skips the refresh when the stored token has already moved on (another caller refreshed), because every refresh rotates the refresh token.

If the stored sign-in is unusable (`services/credentials.py::SpotifyReauthError`: the tokens can't be decrypted, or Spotify answers a refresh with `invalid_grant`, which it does 180 days after sign-in however often the token is refreshed, issue #432), the helper deletes all the user's sessions and raises `ReauthRequired`, a 401 whose handler (registered in `main.py`) also clears the `session_id` / `csrf_token` cookies — otherwise `/auth/status` would still say "authenticated" and the login page would bounce straight back.

That manager is a `RequestTokenManager`, so the same happens when only the refresh token is unreadable and that first shows inside a 401 retry (issue #308); a route that catches broad exceptions around a Spotify call must re-raise `ReauthRequired`, and the manual run routes sign out when a build failed that way.

Jobs record it as `failure_code="credentials_unreadable"` or `"signin_expired"` rather than as a Spotify error.

## Sessions

`sessions.session_id` holds the hex SHA-256 of the cookie value (ORM attribute `Session.session_id_hash`; migration 020 hashed existing rows in place).

`SessionService.get_session` hashes the cookie before looking it up, `create_session` returns the plaintext ID alongside the row because it is the only place it exists, and `delete_session` takes the row. `csrf_token` is stored as is. A loaded `Session` has no plaintext ID to hand back.

## Single user

`auth.py` closes registration once one `User` row exists, so the deployment has exactly one user. The lookup, count and insert run under `_registration_lock` (the app is one uvicorn process), so two simultaneous first sign-ins can't both register.

`OWNER_SPOTIFY_ID`, when set, refuses every other Spotify account at the callback, first sign-in included; unset, the first account to sign in wins.

Consequently `podcasts` is a **deliberately global table** — it has no `user_id`, and the podcast routes do not filter by owner. `playlists` *is* user-scoped (it predates the decision and the column is harmless), but nothing depends on that scoping for security.

If multi-user is ever wanted, adding `Podcast.user_id` and filtering every podcast route is a prerequisite, not an optimisation (issue #154).

## Deleting the account

`DELETE /api/auth/me` (`services/account.py`, issue #266) is required in-app by App Store Guideline 5.1.1(v); both UIs offer it in Settings.

It deletes every table explicitly; the `ondelete="CASCADE"` rules would miss the global ones. The global `podcasts` and `sync_logs` go only when no other user remains, and `app_settings` (server config) survives.

Nothing may write for the user mid-delete: it first closes `locks.account_write_gate`, which every POST/PUT/PATCH/DELETE holds for its whole run (`AccountWriteGateMiddleware`, pure ASGI so `get_db`'s after-response commit stays inside), then takes `library_sync_lock` and `playlist_write_lock` for the jobs; 409 if any stays busy. Gate first, because a manual run holds the gate while waiting for the playlist lock.

Without the gate, a write that validated its session before the delete could land after it, and SQLite reuses the freed user id, so the next account would inherit it.

Spotify is untouched: its playlists stay, and Spotify has no token-revoke endpoint. With no user left, registration reopens.
