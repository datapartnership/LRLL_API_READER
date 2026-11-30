"""Cope with short-lived access tokens pasted into ``tokens.json``.

Entra access tokens expire after about an hour and the reader cannot renew them itself, so:

* :func:`log_token_expiry` reports how long the token is still valid;
* :class:`BearerAuth` reads the token again for every request, so a token pasted into
  ``tokens.json`` mid-run is picked up at once;
* when the token has expired or the API answers ``401``, :class:`TokenProvider` asks the
  user to paste a fresh one (interactive terminals only) and the request is retried.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import sys
from collections.abc import AsyncGenerator, Callable, Generator
from datetime import datetime, timezone
from pathlib import Path

import httpx

from ddplrll_reader.config import AUTHORIZATION_HEADER, Settings

logger = logging.getLogger(__name__)

# Treat a token this close to its expiry as expired, so a request isn't sent just as it lapses.
_EXPIRY_SKEW_SECONDS = 30
_WARN_BELOW_MINUTES = 10


class TokenExpiredError(RuntimeError):
    """The access token expired or was rejected and no fresh one was provided."""


def token_expiry(access_token: str) -> datetime | None:
    """Return the (unverified) ``exp`` time of a JWT, or ``None`` if it cannot be read."""
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.b64decode(payload, altchars=b"-_", validate=True))
        exp = claims.get("exp") if isinstance(claims, dict) else None
        return datetime.fromtimestamp(exp, tz=timezone.utc) if isinstance(exp, (int, float)) else None
    except (binascii.Error, ValueError, UnicodeDecodeError, OverflowError, OSError):
        return None


def is_expired(access_token: str, *, now: datetime | None = None) -> bool:
    """True when the token's ``exp`` has passed (unreadable tokens count as valid)."""
    expiry = token_expiry(access_token)
    if expiry is None:
        return False
    now = now or datetime.now(timezone.utc)
    return (expiry - now).total_seconds() <= _EXPIRY_SKEW_SECONDS


def log_token_expiry(access_token: str) -> None:
    """Log when the token expires, warning when little time is left."""
    expiry = token_expiry(access_token)
    if expiry is None:
        return
    minutes = (expiry - datetime.now(timezone.utc)).total_seconds() / 60
    local = expiry.astimezone().strftime("%H:%M")
    if minutes <= 0:
        logger.warning("The access token expired at %s. Paste a fresh token into tokens.json.", local)
    elif minutes < _WARN_BELOW_MINUTES:
        logger.warning(
            "The access token expires at %s (%.0f min left); long downloads will need a fresh one.",
            local, minutes,
        )
    else:
        logger.info("Access token valid until %s (%.0f min left).", local, minutes)


class TokenProvider:
    """Supplies the current token and obtains a fresh one when it stops working.

    The token is read from *settings* on every call, so edits to ``tokens.json`` take
    effect immediately. A fresh token can only come from the user: when *interactive*
    (default: stdin is a terminal) and the token comes from the token file, the user is
    asked to paste a new one; otherwise :class:`TokenExpiredError` is raised.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        interactive: bool | None = None,
        prompt: Callable[[str], object] = input,
    ) -> None:
        self._settings = settings
        self._interactive = sys.stdin.isatty() if interactive is None else interactive
        self._prompt = prompt
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def current(self) -> str:
        return self._settings.auth_token

    @property
    def _token_path(self) -> Path:
        path = Path(self._settings.token_file)
        return path if path.is_absolute() else Path.cwd() / path

    def _usable(self, token: str, stale: str) -> bool:
        return bool(token) and token != stale and not is_expired(token)

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    async def renew(self, stale: str) -> str:
        """Return a token other than *stale*, asking the user for one if needed."""
        # Concurrent downloads that fail together prompt once; the others reuse the result.
        async with self._get_lock():
            token = self.current()
            if self._usable(token, stale):
                return token
            if self._settings.api_token:
                raise TokenExpiredError(
                    "The access token passed with --api-token / api_token has expired or was "
                    "rejected. Pass a fresh token and run again."
                )
            if not self._interactive:
                raise TokenExpiredError(
                    f"The access token in {self._token_path} has expired or was rejected. "
                    "Paste a fresh token into it and run again; files already downloaded are skipped."
                )

            message = (
                f"\nThe access token has expired or was rejected. Copy a fresh token from the web "
                f"app, paste it into {self._token_path}, save, then press Enter "
                "(Ctrl+C to stop)... "
            )
            while True:
                await asyncio.to_thread(self._prompt, message)
                token = self.current()
                if self._usable(token, stale):
                    log_token_expiry(token)
                    return token
                message = (
                    f"{self._token_path} still holds an expired or rejected token. "
                    "Paste a fresh one, save, then press Enter... "
                )


class BearerAuth(httpx.Auth):
    """httpx auth that sends the current token and retries once with a fresh one on 401."""

    def __init__(self, provider: TokenProvider) -> None:
        self._provider = provider

    @staticmethod
    def _apply(request: httpx.Request, token: str) -> None:
        if token:
            request.headers[AUTHORIZATION_HEADER] = f"Bearer {token}"

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        self._apply(request, self._provider.current())
        yield request

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        token = self._provider.current()
        if token and is_expired(token):
            token = await self._provider.renew(token)
        self._apply(request, token)

        response = yield request
        if response.status_code == 401:
            self._apply(request, await self._provider.renew(token))
            yield request
