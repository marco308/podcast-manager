"""Failures of the stored Spotify sign-in that only a fresh sign-in can fix.

Two things can go wrong with the tokens the app holds: they can't be read
(:class:`~app.services.encryption.TokenDecryptionError`), or Spotify no longer
accepts them (:class:`SpotifySignInExpiredError`). No retry helps with either,
so requests sign the user out and jobs record a ``failure_code`` saying so.
Each error carries its own wording, so callers handle them alike.
"""

from typing import ClassVar


class SpotifyReauthError(Exception):
    """The stored Spotify sign-in is unusable; the user must sign in again."""

    # SyncLog.failure_code. The web client signs out on seeing either one.
    failure_code: ClassVar[str]
    # What a client is told. Fixed text, never the exception's.
    user_message: ClassVar[str]


class SpotifySignInExpiredError(SpotifyReauthError):
    """Spotify rejected the refresh token (``invalid_grant``, issue #432).

    It has expired (Spotify ends a sign-in 180 days after the user authorised
    the app, however often the access token is refreshed), the user removed the
    app's access, or a newer token has replaced it.
    """

    failure_code = "signin_expired"
    user_message = "Your Spotify sign-in has expired. Please sign in again."


def find_reauth_error(exc: BaseException | None) -> SpotifyReauthError | None:
    """The first :class:`SpotifyReauthError` in ``exc``'s cause/context chain.

    Walks the chain because callers wrap the error on the way out
    (``EpisodeFetchError`` raises ``from`` it).
    """
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, SpotifyReauthError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None
