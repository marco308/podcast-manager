# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Podcast Manager is a self-hosted web app that sits on top of Spotify and adds a playlist-management layer. It syncs the user's subscribed Spotify podcasts, lets users assign podcasts directly to managed playlists, and keeps the corresponding Spotify playlists rebuilt automatically via background jobs. A native iOS companion app talks to the same backend.

## Repo Layout

- `ios/` — Native SwiftUI companion app (see `ios/CLAUDE.md` for iOS-specific guidance)
- `site/` — the non-technical project page (one static `index.html`), published to GitHub Pages by `.github/workflows/pages.yml`. The README covers the how; the site covers the what, in plain language. Keep feature claims on both in step with the app.
- `nimbalyst-local/plans/` — scratch planning notes, not shipped code

## Commands

`make help` lists the everyday ones (`run`, `test`, `lint`, `frontend-check`, `ios-test`, `deploy`); the sections below are what they run.

### Backend (Python/FastAPI)

```bash
cd backend
source .venv/bin/activate

# Migrations — Alembic owns the schema; the app never creates tables, so run this
# before serving locally (Docker's entrypoint.sh does it automatically)
alembic upgrade head

# Start server with HTTPS (required for Spotify OAuth; see mkcert setup below)
uvicorn app.main:app --reload \
  --ssl-keyfile=./certs/localhost+2-key.pem \
  --ssl-certfile=./certs/localhost+2.pem

```

### Local HTTPS Setup (Required for OAuth)

Spotify OAuth rejects `localhost` and non-HTTPS redirects. Generate certs with mkcert:

```bash
cd backend && mkdir -p certs && cd certs
mkcert -install
mkcert localhost 127.0.0.1 ::1
```

Use `127.0.0.1` (not `localhost`) in `SPOTIFY_REDIRECT_URI`.

### Testing Against a Real Spotify Account Without Re-Login

Log in through the browser once against the local server. After that, `python -m scripts.dev_session` (from `backend/`) creates a 30-day session for the single local user and writes a curl cookie jar to `data/dev-session/cookies.txt` (gitignored), so you can run `curl -k -b data/dev-session/cookies.txt https://127.0.0.1:8000/api/...`. Mutating requests also need `X-CSRF-Token` from `data/dev-session/session.json`. The Spotify access token renews itself from the stored refresh token. Don't copy the production user row across: PKCE refresh tokens rotate, so production and local would keep invalidating each other.

- Deployment (`./deploy.sh`, Swarm, migrations, production hosts): see the `deploy` skill. `deploy.sh` pins each image by digest (`<ref>:<sha>@sha256:…`), resolved with `docker buildx imagetools inspect` before any service is touched, because Swarm's own tag-to-digest resolution has failed silently on the owner's swarm.
- Estate-wide facts for the owner's deployment (hosts, ingress, DNS, backups, monitoring, the private stack file in `podcast-manager-deploy`) live in the private `marcuslab-docs` repo, not here. Read the relevant `estate/` page before changing any of them, and update it in the same piece of work. Facts about the app itself stay in this repo.
- Releases (`vX.Y.Z` tags → versioned images and a GitHub Release, the "Unreleased" draft that tracks what hasn't been released, and when to cut one): see the `release` skill. After merging a PR or deploying, check whether a release is due and say so.

## Architecture

The detail is in `docs/`. Read the page for the area you're changing, and update it in the same pull request.

| Page | Covers |
|---|---|
| [auth.md](docs/architecture/auth.md) | web and app sign-in, Spotify tokens in routes, sessions, single user, account deletion |
| [jobs.md](docs/architecture/jobs.md) | the daily job, run times, job status, run history, manual runs |
| [playlists.md](docs/architecture/playlists.md) | assignments, ordering, reading episodes, sleep and disabled playlists, linking |
| [library-sync.md](docs/architecture/library-sync.md) | podcast attributes, the sync and when a missing show is deleted |
| [operations.md](docs/architecture/operations.md) | migrations, foreign keys, hardening, logs and metrics |
| [old-app-versions.md](docs/old-app-versions.md) | code kept for old iOS builds, and when it can go |
| [design/](docs/design) | why assignment rules and sleep playlists work the way they do |

### Rules that are easy to break

- **Sign-in is cookie-based.** Changing requests need the `X-CSRF-Token` header. Mutating routes depend on `validate_csrf_token`, never on the session alone.
- **Routes get their Spotify client from `routers/_deps.py::spotify_client`**, never by building one. A route that catches broad exceptions around a Spotify call must re-raise `ReauthRequired`.
- **Every rebuild fully replaces the Spotify playlist.** A build where no show could be read must fail, not write an empty list.
- **A disabled playlist is never written to on Spotify**, by any path.
- **Anything that writes to a Spotify playlist holds `locks.playlist_write_lock`**, and a library sync holds `locks.library_sync_lock` until its commit is done.
- **The app is single-user and `podcasts` is global on purpose.** It has no `user_id`.
- **Migrations are one linear chain with one head.** If two branches add one, relink the later one's `down_revision`.
- **Log ids, never contents:** no tokens, cookies, emails or Spotify data.
- **The iOS app updates later than the server.** Don't remove or rename a response field, or require a new request field, until [old-app-versions.md](docs/old-app-versions.md) says the builds using it are gone.

## Environment Setup

Copy `backend/.env.example` to `backend/.env`. The non-obvious values:

```bash
SPOTIFY_REDIRECT_URI=https://127.0.0.1:8000/api/auth/callback   # 127.0.0.1, NOT localhost
ENCRYPTION_KEY=...   # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

- Spotify API constraints (removed batch endpoints, remaining endpoints, 429 handling): see the `spotify-api` skill.

## Testing

Backend tests live in `backend/tests/` (`unit/`, `integration/` and the migration tests) and run with pytest: `uv sync --extra dev`, then `pytest tests` from `backend/`. Name a test file after the behaviour it covers, not the issue. `tests/conftest.py` injects dummy env vars, so no `.env` is needed.

The frontend has Vitest tests next to the code they cover (`npm test`). The iOS `PodcastManagerTests` target covers model decoding, CSRF retries, runs and `DemoBackend`; the demo tests double as checks that the app mirrors backend validation.

CI runs the backend and frontend suites plus the lint, format and build checks on every PR, and the iOS tests when `ios/` changes (`.github/workflows/ios.yml`).

## iOS Companion App

Non-trivial SwiftUI app living in `ios/`. When working on anything iOS-specific, read `ios/CLAUDE.md` — it covers the XcodeGen workflow, the gitignored `Local.yml` for signing/server-URL build overrides, TestFlight upload commands, keychain-backed auth, and the custom `Podcast` `Codable` handling for partial schemas. The backend server URL is configured at runtime on the login screen (falling back to the `DefaultServerURL` Info.plist value, if the build set one).
