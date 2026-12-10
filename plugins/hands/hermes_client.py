"""Minimal, redacted async HTTP client for Hermes Agent v1.0.0 API Server."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

log = logging.getLogger("hakimi_plugin_hands")

DEFAULT_HERMES_BASE_URL = "http://hermes-agent:8642"
DEFAULT_CONTROL_TIMEOUT_SECONDS = 15.0
DEFAULT_CHAT_TIMEOUT_SECONDS = 300.0
_MAX_RESPONSE_CHARS = 32_000


class HermesClientError(Exception):
    """Constant-code Hermes upstream failure with redacted detail."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class HermesChatResult:
    """Normalized response from a synchronous Hermes session chat turn."""

    session_id: str
    content: str
    status: str = "completed"
    model: str = ""
    provider: str = ""
    usage: dict[str, Any] | None = None


def validate_hermes_base_url(raw: str) -> str:
    """Validate and normalize a Hermes API Server base URL."""
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned:
        raise HermesClientError("hermes_unconfigured", "missing HERMES_API_URL")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise HermesClientError(
            "hermes_invalid_url", "HERMES_API_URL must be http(s)://host[:port]"
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HermesClientError(
            "hermes_invalid_url", "HERMES_API_URL must not contain credentials or query"
        )
    return cleaned


def _redact(text: str, secret: str) -> str:
    if not text:
        return ""
    out = text
    if secret and len(secret) >= 6:
        out = out.replace(secret, "[REDACTED]")
    return out[:300]


def _extract_session_id(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    sess = data.get("session")
    if isinstance(sess, dict):
        for key in ("id", "session_id"):
            val = sess.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in ("id", "session_id"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_error_detail(resp: httpx.Response, secret: str) -> str:
    try:
        body = resp.json()
        if isinstance(body, dict):
            err = body.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("code") or "")
                if msg:
                    return _redact(msg, secret)
            elif isinstance(err, str) and err:
                return _redact(err, secret)
            detail = body.get("detail") or body.get("message")
            if isinstance(detail, str) and detail:
                return _redact(detail, secret)
    except Exception:
        pass
    return _redact(resp.text or f"HTTP {resp.status_code}", secret)


class HermesApiClient:
    """Direct internal-network async client for Hermes `/api/sessions/*` and `/v1/models`."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        http: httpx.AsyncClient | None = None,
        control_timeout: float = DEFAULT_CONTROL_TIMEOUT_SECONDS,
        chat_timeout: float = DEFAULT_CHAT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = validate_hermes_base_url(base_url)
        clean_key = str(api_key or "").strip()
        if len(clean_key) < 16:
            raise HermesClientError("hermes_unconfigured", "missing or too-short HERMES_API_KEY")
        self._api_key = clean_key
        self._control_timeout = max(2.0, float(control_timeout))
        self._chat_timeout = max(10.0, float(chat_timeout))
        self._owns_http = http is None
        self._http = (
            http
            if http is not None
            else httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(self._control_timeout, connect=8.0),
            )
        )

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
        allow_404: bool = False,
    ) -> tuple[int, Any]:
        url = f"{self.base_url}{path}"
        eff_timeout = self._control_timeout if timeout is None else max(2.0, float(timeout))
        try:
            resp = await self._http.request(
                method,
                url,
                headers=self._headers(),
                json=json_body,
                timeout=httpx.Timeout(eff_timeout, connect=8.0),
            )
        except httpx.TimeoutException as exc:
            raise HermesClientError("hermes_timeout", f"{method} {path} timed out") from exc
        except httpx.HTTPError as exc:
            raise HermesClientError(
                "hermes_unreachable", _redact(type(exc).__name__, self._api_key)
            ) from exc

        code = resp.status_code
        if allow_404 and code == 404:
            return 404, None
        if code in (401, 403):
            raise HermesClientError(
                "hermes_auth_failed", _extract_error_detail(resp, self._api_key)
            )
        if code == 404:
            raise HermesClientError(
                "hermes_session_not_found", _extract_error_detail(resp, self._api_key)
            )
        if code == 409:
            raise HermesClientError(
                "hermes_session_conflict", _extract_error_detail(resp, self._api_key)
            )
        if code in (429, 503):
            raise HermesClientError("hermes_busy", _extract_error_detail(resp, self._api_key))
        if code >= 400:
            raise HermesClientError(
                "hermes_turn_failed", _extract_error_detail(resp, self._api_key)
            )

        if code == 204 or not resp.content:
            return code, {}
        try:
            return code, resp.json()
        except ValueError as exc:
            raise HermesClientError("hermes_bad_response", "invalid JSON from Hermes") from exc

    async def health_check(self) -> bool:
        """Verify Hermes API Server reachability and Bearer auth via `GET /v1/models`."""
        try:
            status, data = await self._request(
                "GET", "/v1/models", timeout=min(8.0, self._control_timeout)
            )
            return status == 200 and isinstance(data, dict)
        except HermesClientError:
            return False

    async def create_session(
        self,
        *,
        title: str = "",
        system_prompt: str = "",
        session_id: str | None = None,
    ) -> str:
        """Create an empty Hermes session and return its canonical `session_id`."""
        payload: dict[str, Any] = {}
        if session_id:
            payload["id"] = session_id
        if title:
            payload["title"] = title[:120]
        if system_prompt:
            payload["system_prompt"] = system_prompt
        _, data = await self._request("POST", "/api/sessions", json_body=payload)
        created_id = _extract_session_id(data)
        if not created_id:
            raise HermesClientError("hermes_bad_response", "missing session id in create_session")
        return created_id

    async def lock_model(
        self,
        session_id: str,
        *,
        model: str,
        provider: str = "google-ai-ultra",
    ) -> dict[str, Any]:
        """Lock a Hermes session to a specific provider/model."""
        safe_id = quote(session_id, safe="")
        payload: dict[str, Any] = {
            "model": model,
            "provider": provider,
            "require_model_lock": True,
        }
        _, data = await self._request("POST", f"/api/sessions/{safe_id}/model", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def fork_session(self, source_session_id: str, *, title: str = "") -> str:
        """Branch an existing Hermes session into a new independent child session."""
        safe_id = quote(source_session_id, safe="")
        payload: dict[str, Any] = {}
        if title:
            payload["title"] = title[:120]
        _, data = await self._request("POST", f"/api/sessions/{safe_id}/fork", json_body=payload)
        forked_id = _extract_session_id(data)
        if not forked_id:
            raise HermesClientError("hermes_bad_response", "missing session id in fork_session")
        return forked_id

    async def chat(
        self,
        session_id: str,
        message: str,
        *,
        model: str | None = None,
        provider: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> HermesChatResult:
        """Run one synchronous Hermes agent turn on an existing session."""
        safe_id = quote(session_id, safe="")
        payload: dict[str, Any] = {"message": message}
        if model:
            payload["model"] = model
        if provider:
            payload["provider"] = provider
        _, data = await self._request(
            "POST",
            f"/api/sessions/{safe_id}/chat",
            json_body=payload,
            timeout=self._chat_timeout if timeout is None else timeout,
        )
        if not isinstance(data, dict):
            raise HermesClientError("hermes_bad_response", "unexpected session chat payload")
        msg_obj = data.get("message")
        content = ""
        if isinstance(msg_obj, dict):
            raw_content = msg_obj.get("content")
            if isinstance(raw_content, str):
                content = raw_content
        elif isinstance(data.get("content"), str):
            content = data["content"]
        content = (
            _redact(content, self._api_key)
            if len(content) <= 300
            else (content.replace(self._api_key, "[REDACTED]")[:_MAX_RESPONSE_CHARS])
        )
        eff_id = _extract_session_id(data) or session_id
        runtime = data.get("runtime") if isinstance(data.get("runtime"), dict) else {}
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
        return HermesChatResult(
            session_id=eff_id,
            content=content.strip(),
            status=str(data.get("status") or "completed"),
            model=str(runtime.get("model") or model or ""),
            provider=str(runtime.get("provider") or provider or ""),
            usage=usage,
        )

    async def archive_session(self, session_id: str) -> bool:
        """Archive a finished Hermes session (`PATCH /api/sessions/{id}`)."""
        safe_id = quote(session_id, safe="")
        status, _ = await self._request(
            "PATCH",
            f"/api/sessions/{safe_id}",
            json_body={"archived": True},
            allow_404=True,
        )
        return status != 404

    async def delete_session(self, session_id: str) -> bool:
        """Delete an ephemeral Hermes session (`DELETE /api/sessions/{id}`)."""
        safe_id = quote(session_id, safe="")
        status, _ = await self._request(
            "DELETE",
            f"/api/sessions/{safe_id}",
            allow_404=True,
        )
        return status != 404
