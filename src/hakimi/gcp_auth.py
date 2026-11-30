"""Shared GCP Service Account validation, RS256 JWT minting, OAuth2 exchange, and token cache.

Supports explicit RSA Service Account JSON keys only — never ADC, user OAuth,
domain-wide delegation (``subject``), or impersonation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import jwt
from google.oauth2 import service_account

from .security import Rejected

TOKEN_URI = "https://oauth2.googleapis.com/token"
JWT_BEARER_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"
MAX_SERVICE_ACCOUNT_BYTES = 65536
MAX_TOKEN_JSON_BYTES = 16384
TOKEN_EXPIRY_SAFETY_MARGIN_SECONDS = 30
MIN_TOKEN_TTL_SECONDS = 60
MAX_TOKEN_TTL_SECONDS = 3600

SA_EMAIL_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+\.iam\.gserviceaccount\.com$")


def service_account_fingerprint(raw: str | Mapping[str, Any]) -> str:
    """Return a stable SHA-256 fingerprint for a raw SA JSON string or mapping."""
    if isinstance(raw, str):
        payload = raw.encode("utf-8", errors="surrogatepass")
    else:
        payload = json.dumps(raw, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8", errors="surrogatepass"
        )
    return hashlib.sha256(payload).hexdigest()


def token_cache_fingerprint(sa_info: Mapping[str, Any]) -> str:
    """Return a short cache-key fingerprint scoped to SA email and private key."""
    return hashlib.sha256(
        (str(sa_info.get("client_email", "")) + "|" + str(sa_info.get("private_key", ""))).encode(
            "utf-8"
        )
    ).hexdigest()[:16]


def validate_service_account_info(
    raw: str | Mapping[str, Any],
    *,
    error_code: str = "gcp_credentials_invalid",
    probe_scope: str | None = None,
) -> dict[str, Any]:
    """Strictly validate an explicit RSA GCP service account JSON key without delegation."""
    if isinstance(raw, str):
        try:
            encoded = raw.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise Rejected(error_code) from None
        if len(encoded) > MAX_SERVICE_ACCOUNT_BYTES:
            raise Rejected(error_code)
        try:
            info = json.loads(raw)
        except ValueError:
            raise Rejected(error_code) from None
    elif isinstance(raw, Mapping):
        info = dict(raw)
        try:
            serialized = json.dumps(info).encode("utf-8")
        except (TypeError, ValueError):
            raise Rejected(error_code) from None
        if len(serialized) > MAX_SERVICE_ACCOUNT_BYTES:
            raise Rejected(error_code)
    else:
        raise Rejected(error_code)

    if not isinstance(info, dict):
        raise Rejected(error_code)
    if info.get("type") != "service_account" or info.get("token_uri") != TOKEN_URI:
        raise Rejected(error_code)
    # No ADC, user OAuth, domain-wide delegation, impersonation, or subject field.
    if info.get("subject"):
        raise Rejected(error_code)
    client_email = info.get("client_email")
    if (
        not isinstance(client_email, str)
        or not SA_EMAIL_RE.fullmatch(client_email)
        or any(ch.isspace() for ch in client_email)
    ):
        raise Rejected(error_code)
    private_key = info.get("private_key")
    if not isinstance(private_key, str) or not private_key.strip():
        raise Rejected(error_code)
    project_id = info.get("project_id", "")
    if project_id is not None and not isinstance(project_id, str):
        raise Rejected(error_code)
    try:
        key = serialization.load_pem_private_key(private_key.encode("utf-8"), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise Rejected(error_code)
        scopes = [probe_scope] if probe_scope else None
        service_account.Credentials.from_service_account_info(info, scopes=scopes)
    except Rejected:
        raise
    except Exception:
        raise Rejected(error_code) from None
    return info


def load_service_account_file(
    path: Path | None,
    *,
    scopes: Sequence[str],
    error_code: str = "drive_credentials_invalid",
) -> service_account.Credentials:
    """Read, strictly validate, and construct Credentials from a local SA JSON key file."""
    if path is None:
        raise Rejected(error_code)
    try:
        if path.stat().st_size > MAX_SERVICE_ACCOUNT_BYTES:
            raise Rejected(error_code)
        raw_text = path.read_bytes().decode("utf-8", errors="strict")
    except Rejected:
        raise
    except (OSError, UnicodeDecodeError):
        raise Rejected(error_code) from None
    info = validate_service_account_info(raw_text, error_code=error_code)
    try:
        return service_account.Credentials.from_service_account_info(info, scopes=list(scopes))
    except Exception:
        raise Rejected(error_code) from None


def mint_service_account_jwt(
    credentials: service_account.Credentials,
    scope: str,
    *,
    now: int | None = None,
    token_uri: str = TOKEN_URI,
    lifetime_seconds: int = MAX_TOKEN_TTL_SECONDS,
) -> str:
    """Mint a signed RS256 OAuth2 JWT assertion for ``credentials`` and ``scope``."""
    iat = int(time.time()) if now is None else int(now)
    return jwt.encode(
        credentials.signer,
        {
            "iss": credentials.service_account_email,
            "scope": scope,
            "aud": token_uri,
            "iat": iat,
            "exp": iat + int(lifetime_seconds),
        },
    ).decode("ascii")


def mint_jwt_from_sa_info(
    sa_info: Mapping[str, Any],
    scope: str,
    *,
    now: int | None = None,
    token_uri: str = TOKEN_URI,
    lifetime_seconds: int = MAX_TOKEN_TTL_SECONDS,
) -> str:
    """Build service account credentials from ``sa_info`` and mint an RS256 JWT assertion."""
    creds = service_account.Credentials.from_service_account_info(dict(sa_info), scopes=[scope])
    return mint_service_account_jwt(
        creds,
        scope,
        now=now,
        token_uri=token_uri,
        lifetime_seconds=lifetime_seconds,
    )


async def exchange_jwt_for_access_token(
    client: httpx.AsyncClient,
    assertion: str,
    *,
    token_uri: str = TOKEN_URI,
    max_bytes: int = MAX_TOKEN_JSON_BYTES,
    error_code: str = "gcp_token_failed",
) -> tuple[str, int]:
    """Exchange a signed JWT assertion at Google's OAuth2 token endpoint with bounded reads."""
    async with client.stream(
        "POST",
        token_uri,
        data={
            "grant_type": JWT_BEARER_GRANT_TYPE,
            "assertion": assertion,
        },
        follow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise Rejected(error_code)
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > max_bytes:
                raise Rejected(error_code)
    try:
        payload = json.loads(body)
    except ValueError:
        raise Rejected(error_code) from None
    if not isinstance(payload, dict):
        raise Rejected(error_code)
    access_token = payload.get("access_token")
    raw_expires = payload.get("expires_in", 0)
    if isinstance(raw_expires, bool):
        expires_in = 0
    else:
        try:
            expires_in = int(raw_expires)
        except (TypeError, ValueError):
            expires_in = 0
    if (
        not isinstance(access_token, str)
        or not access_token
        or not MIN_TOKEN_TTL_SECONDS <= expires_in <= MAX_TOKEN_TTL_SECONDS
    ):
        raise Rejected(error_code)
    return access_token, expires_in


class GcpServiceAccountTokenCache:
    """Thread-safe and async-safe RS256 Service Account OAuth2 bearer token cache."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        safety_margin_seconds: float = TOKEN_EXPIRY_SAFETY_MARGIN_SECONDS,
        token_uri: str = TOKEN_URI,
    ) -> None:
        self._clock = clock
        self._monotonic = monotonic
        self._safety_margin = float(safety_margin_seconds)
        self._token_uri = token_uri
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self._thread_lock = threading.Lock()
        self._async_lock = asyncio.Lock()

    @staticmethod
    def cache_key(scope: str, sa_info: Mapping[str, Any]) -> tuple[str, str]:
        return (scope, token_cache_fingerprint(sa_info))

    def get_cached(self, key: tuple[str, str]) -> tuple[str, float] | None:
        now_mono = self._monotonic()
        with self._thread_lock:
            cached = self._tokens.get(key)
            if cached and cached[0] and now_mono < cached[1]:
                return cached
        return None

    def store_cached(self, key: tuple[str, str], token: str, expires_in: int) -> float:
        expires_at = self._monotonic() + int(expires_in) - self._safety_margin
        with self._thread_lock:
            self._tokens[key] = (token, expires_at)
        return expires_at

    def evict_sync(self, key: tuple[str, str], stale_token: str | None = None) -> bool:
        with self._thread_lock:
            cached = self._tokens.get(key)
            if cached is not None and (stale_token is None or cached[0] == stale_token):
                self._tokens.pop(key, None)
                return True
        return False

    async def evict(self, key: tuple[str, str], stale_token: str | None = None) -> bool:
        async with self._async_lock:
            return self.evict_sync(key, stale_token=stale_token)

    def clear(self) -> None:
        with self._thread_lock:
            self._tokens.clear()

    async def mint_and_exchange_unlocked(
        self,
        client: httpx.AsyncClient,
        *,
        scope: str,
        sa_info: Mapping[str, Any] | None = None,
        credentials: service_account.Credentials | None = None,
        cache_key: tuple[str, str] | None = None,
        credentials_error_code: str = "gcp_credentials_invalid",
        token_error_code: str = "gcp_token_failed",
    ) -> tuple[str, float]:
        """Mint JWT off-loop, exchange for an access token, and populate cache.

        Callers must hold ``self._async_lock``.
        """
        now = int(self._clock())
        try:
            if credentials is not None:
                assertion = await asyncio.to_thread(
                    mint_service_account_jwt,
                    credentials,
                    scope,
                    now=now,
                    token_uri=self._token_uri,
                )
            elif sa_info is not None:
                assertion = await asyncio.to_thread(
                    mint_jwt_from_sa_info,
                    sa_info,
                    scope,
                    now=now,
                    token_uri=self._token_uri,
                )
            else:
                raise Rejected(credentials_error_code)
        except Rejected:
            raise
        except Exception:
            raise Rejected(credentials_error_code) from None

        access_token, expires_in = await exchange_jwt_for_access_token(
            client,
            assertion,
            token_uri=self._token_uri,
            error_code=token_error_code,
        )
        expires_at = self._monotonic() + expires_in - self._safety_margin
        if cache_key is not None:
            with self._thread_lock:
                self._tokens[cache_key] = (access_token, expires_at)
        return access_token, expires_at

    async def get_token_for_sa_info(
        self,
        client: httpx.AsyncClient,
        scope: str,
        sa_info: Mapping[str, Any],
        *,
        credentials_error_code: str = "gcp_credentials_invalid",
        token_error_code: str = "gcp_token_failed",
    ) -> str:
        """Return a cached or freshly exchanged bearer token for ``(scope, sa_info)``."""
        key = self.cache_key(scope, sa_info)
        async with self._async_lock:
            cached = self.get_cached(key)
            if cached is not None:
                return cached[0]
            access_token, _ = await self.mint_and_exchange_unlocked(
                client,
                scope=scope,
                sa_info=sa_info,
                cache_key=key,
                credentials_error_code=credentials_error_code,
                token_error_code=token_error_code,
            )
            return access_token


__all__ = [
    "JWT_BEARER_GRANT_TYPE",
    "MAX_SERVICE_ACCOUNT_BYTES",
    "MAX_TOKEN_JSON_BYTES",
    "MAX_TOKEN_TTL_SECONDS",
    "MIN_TOKEN_TTL_SECONDS",
    "SA_EMAIL_RE",
    "TOKEN_EXPIRY_SAFETY_MARGIN_SECONDS",
    "TOKEN_URI",
    "GcpServiceAccountTokenCache",
    "exchange_jwt_for_access_token",
    "load_service_account_file",
    "mint_jwt_from_sa_info",
    "mint_service_account_jwt",
    "service_account_fingerprint",
    "token_cache_fingerprint",
    "validate_service_account_info",
]
