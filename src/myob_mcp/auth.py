from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .config import MyobConfig

logger = logging.getLogger(__name__)

AUTH_URL = "https://secure.myob.com/oauth2/account/authorize"
TOKEN_URL = "https://secure.myob.com/oauth2/v1/authorize"


class AuthError(Exception):
    pass


class MyobAuth:
    def __init__(self, config: MyobConfig) -> None:
        self._config = config
        self._tokens: dict[str, Any] | None = self._load_tokens()
        self._oauth_state: str | None = None
        # Serialises refresh WITHIN this process so two concurrent tool calls on
        # an expired token coalesce onto one refresh instead of both entering the
        # cross-process flock and dead-locking the event loop (see _flock).
        self._refresh_lock = asyncio.Lock()

    @property
    def _token_file(self) -> Path:
        return Path(self._config.token_path)

    @asynccontextmanager
    async def _flock(self, timeout: float = 30.0, poll: float = 0.1):
        """Cross-process exclusive lock guarding the rotating refresh token.

        Uses a separate ``<token_path>.lock`` file (never the token file, which
        gets truncated on write). flock is advisory + Linux-only, which is fine
        for the Debian host + Linux container on a same-kernel bind mount.

        Acquired **non-blocking** (``LOCK_NB``) and polled with ``await
        asyncio.sleep`` so a peer holding the lock never freezes this process's
        event loop. The old blocking ``fcntl.flock(LOCK_EX)`` ran on the loop:
        under two concurrent refreshes, coroutine A took the lock and parked at
        ``await httpx.post``, coroutine B's blocking flock then froze the loop,
        A could never resume to release, and the whole process (and every peer
        waiting on the same inode) dead-locked forever. The ``timeout`` also
        turns a genuinely stuck peer into a clean error instead of a hang.
        """
        path = self._token_file
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(path.name + ".lock")
        f = open(lock_path, "a")
        try:
            deadline = time.time() + timeout
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.time() >= deadline:
                        raise AuthError(
                            f"Timed out after {timeout}s acquiring the OAuth "
                            "token lock; another process may be stuck."
                        )
                    await asyncio.sleep(poll)
            yield
        finally:
            try:
                fcntl.flock(f, fcntl.LOCK_UN)
            finally:
                f.close()

    def _load_tokens(self, quiet: bool = False) -> dict[str, Any] | None:
        path = self._token_file
        if not path.exists():
            return None
        try:
            with open(path) as f:
                tokens = json.load(f)
            if not quiet:
                logger.info("Loaded OAuth tokens from %s", path)
            return tokens
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to load tokens: %s", e)
            return None

    def _save_tokens(self, tokens: dict[str, Any]) -> None:
        # Atomic write: the caller MUST hold self._flock() (a second flock on the
        # same fd in this process would self-block). tmp is opened 0o600 so the
        # refresh token never lands in a umask-readable file; fsync + os.replace
        # keep the unlocked startup _load_tokens() from ever seeing a half write.
        path = self._token_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(tokens, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        logger.info("Saved OAuth tokens to %s", path)

    def get_authorization_url(self) -> str:
        self._oauth_state = secrets.token_urlsafe(32)
        scopes = " ".join(self._config.scopes)
        params = {
            "client_id": self._config.client_id,
            "redirect_uri": self._config.redirect_uri,
            "response_type": "code",
            "scope": scopes,
            # NOTE: do NOT send prompt=consent. For AccountRight (GUID-based)
            # company files, MYOB rejects the authorize request with
            # "something went wrong and we couldn't connect the app".
            # prompt=consent / businessId is a MYOB Business (Essentials)
            # concept; AccountRight uses the company file GUID, which we get
            # from the /accountright/ registry or default_company_file_id.
            "state": self._oauth_state,
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def exchange_code(
        self, code: str, business_id: str | None = None
    ) -> dict[str, Any]:
        payload = {
            "client_id": self._config.client_id,
            "client_secret": self._config.client_secret,
            "redirect_uri": self._config.redirect_uri,
            "grant_type": "authorization_code",
            "code": code,
        }
        async with httpx.AsyncClient() as client:
            resp = await client.post(TOKEN_URL, data=payload, timeout=30.0)

        if resp.status_code != 200:
            raise AuthError(f"Token exchange failed ({resp.status_code}): {resp.text}")

        data = resp.json()
        tokens = {
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "expires_at": time.time() + int(data.get("expires_in", 1200)),
            "scope": data.get("scope", ""),
        }
        # Save businessId (company file GUID) from OAuth redirect
        if business_id:
            tokens["business_id"] = business_id
            logger.info("Captured company file ID (businessId): %s", business_id)
        self._tokens = tokens
        async with self._flock():
            self._save_tokens(tokens)
        logger.info("OAuth authorization completed successfully")
        return tokens

    async def refresh_access_token(self, force: bool = False) -> dict[str, Any]:
        """Refresh under a cross-process lock, adopting a peer's rotation.

        ``force=True`` bypasses the freshness early-return so the reactive 401
        path (a revoked-but-unexpired access token) and the ``oauth_refresh``
        keepalive both hit the network — a keepalive that no-ops on a fresh
        token never resets the rolling 7-day refresh-token window.
        """
        async with self._refresh_lock:
            # In-process fast path: while we queued on _refresh_lock a peer
            # coroutine in THIS process may have just refreshed. Adopt its fresh
            # token rather than take the cross-process lock or hit the network
            # again. force=True (keepalive / reactive 401) always proceeds so the
            # rolling refresh-token window still advances.
            if not force:
                current = self._tokens or {}
                if current.get("refresh_token") and (
                    current.get("expires_at", 0) > time.time() + 60
                ):
                    return self._tokens

            async with self._flock():
                # Re-read disk under the lock: another process may have rotated
                # the refresh token, killing ours in memory.
                intended = (self._tokens or {}).get("refresh_token")
                disk = self._load_tokens(quiet=True)
                adopted = False
                if (
                    disk
                    and disk.get("refresh_token")
                    and disk.get("refresh_token") != intended
                ):
                    self._tokens = disk
                    adopted = True
                    logger.info("Adopted refreshed OAuth tokens from disk")

                if not self._tokens or not self._tokens.get("refresh_token"):
                    raise AuthError(
                        "No refresh token available. Run oauth_authorize first."
                    )

                # Adopted or proactively-fresh tokens skip the network call. A
                # forced call still returns early when adoption happened — the
                # peer's fresh token satisfies the 401 that was raised by our
                # pre-rotation access token.
                fresh = self._tokens.get("expires_at", 0) > time.time() + 60
                if fresh and (not force or adopted):
                    return self._tokens

                payload = {
                    "client_id": self._config.client_id,
                    "client_secret": self._config.client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": self._tokens["refresh_token"],
                }
                async with httpx.AsyncClient() as client:
                    resp = await client.post(
                        TOKEN_URL, data=payload, timeout=30.0
                    )

                if resp.status_code != 200:
                    raise AuthError(
                        f"Token refresh failed ({resp.status_code}): {resp.text}"
                    )

                data = resp.json()
                tokens = {
                    "access_token": data["access_token"],
                    "refresh_token": data.get(
                        "refresh_token", self._tokens["refresh_token"]
                    ),
                    "expires_at": time.time() + int(data.get("expires_in", 1200)),
                    "scope": data.get("scope", ""),
                }
                # Preserve businessId across refreshes
                if self._tokens.get("business_id"):
                    tokens["business_id"] = self._tokens["business_id"]
                self._tokens = tokens
                self._save_tokens(tokens)
                logger.info("OAuth token refreshed successfully")
                return tokens

    async def get_valid_token(self) -> str:
        if not self._tokens:
            raise AuthError("Not authenticated. Run oauth_authorize first.")

        # Refresh if token expires within 60 seconds
        if time.time() > self._tokens["expires_at"] - 60:
            await self.refresh_access_token()

        return self._tokens["access_token"]

    def get_token_status(self) -> dict[str, Any]:
        if not self._tokens:
            return {
                "authenticated": False,
                "message": "Not authenticated. Run oauth_authorize to connect.",
            }

        expires_at = self._tokens.get("expires_at", 0)
        expires_in = max(0, int(expires_at - time.time()))
        status: dict[str, Any] = {
            "authenticated": True,
            "expires_in_seconds": expires_in,
            "has_refresh_token": bool(self._tokens.get("refresh_token")),
        }
        if self._tokens.get("business_id"):
            status["company_file_id"] = self._tokens["business_id"]
        return status


async def run_oauth_callback_server(
    auth: MyobAuth, *, port: int = 33333, timeout: int = 120
) -> None:
    """Start a minimal HTTP server to capture the OAuth callback.

    ``port``/``timeout`` are keyword-only so a caller's larger timeout can never
    positionally bind to ``port``. Only a request carrying a real ``code`` or
    ``error`` param completes the wait; anything else (browser preconnects,
    ``/favicon.ico``, health checks) gets a 404 and the server keeps listening.
    """
    result: dict[str, Any] = {}
    event = asyncio.Event()

    async def handle_connection(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        completed = False
        try:
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=10)
            except asyncio.TimeoutError:
                return  # preconnect socket that sent no bytes — keep listening
            request_str = request_line.decode("utf-8", errors="replace")

            # Parse GET /callback?code=...&... HTTP/1.1
            parts = request_str.split(" ")
            if len(parts) < 2:
                return
            url = urlparse(parts[1])
            params = parse_qs(url.query)

            status = "200 OK"
            if "code" in params:
                completed = True
                # Validate CSRF state parameter
                callback_state = params.get("state", [None])[0]
                expected_state = auth._oauth_state
                auth._oauth_state = None  # Clear after use
                if not callback_state or callback_state != expected_state:
                    logger.warning("OAuth state mismatch: possible CSRF attempt")
                    body = (
                        "<html><body><h1>Authorization Failed</h1>"
                        "<p>Invalid state parameter. "
                        "Please try authorizing again.</p></body></html>"
                    )
                    result["error"] = "OAuth state mismatch"
                else:
                    code = params["code"][0]
                    business_id = params.get("businessId", [None])[0]
                    try:
                        await auth.exchange_code(code, business_id=business_id)
                        body = (
                            "<html><body>"
                            "<h1>Authorization Successful</h1>"
                            "<p>You can close this tab and "
                            "return to Claude.</p>"
                            "</body></html>"
                        )
                        result["success"] = True
                    except Exception as e:
                        body = (
                            f"<html><body>"
                            f"<h1>Authorization Failed</h1>"
                            f"<p>{e}</p></body></html>"
                        )
                        result["error"] = str(e)
            elif "error" in params:
                completed = True
                error = params.get("error_description", params["error"])[0]
                body = (
                    f"<html><body><h1>Authorization Failed</h1>"
                    f"<p>{error}</p></body></html>"
                )
                result["error"] = error
            else:
                # Not an OAuth callback — don't complete the wait.
                status = "404 Not Found"
                body = "<html><body><h1>Not Found</h1></body></html>"

            response = (
                f"HTTP/1.1 {status}\r\n"
                f"Content-Type: text/html\r\n"
                f"Content-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n"
                f"{body}"
            )
            writer.write(response.encode())
            await writer.drain()
        finally:
            writer.close()
            if completed:
                event.set()

    server = await asyncio.start_server(handle_connection, "127.0.0.1", port)
    logger.info("OAuth callback server listening on port %d", port)

    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        raise AuthError(f"OAuth callback timed out after {timeout} seconds")
    finally:
        server.close()
        await server.wait_closed()

    if "error" in result:
        raise AuthError(result["error"])
