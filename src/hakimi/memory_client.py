"""Zone-scoped async HTTP client adapter for the unified ``hakimi-memory`` service.

Enforces strict capability separation across the four physical security zones:
- Zone 2 (``Zone2OwnerClient``): holds ``owner_token`` ONLY; minted exclusively via
  ``MemoryServiceClient.owner_client(cap)`` after verifying ``MemoryCapability`` (or explicit
  ``system_trusted=True`` for verified kernel/admin paths).
- Zone S (``ZoneSSelfClient``): holds ``self_token`` ONLY; physically never holds or references
  ``owner_token``. Stores and recalls Hakimi's independent Self experiences.
- Zone 1 (``Zone1SessionClient``): holds ``session_token`` ONLY; physically never holds or
  references ``owner_token``. Sends canonical ``scope`` + ``X-Hakimi-Session-Scope`` header.
- Zone 0 (``Zone0WorldClient``): holds ``world_token`` ONLY; physically refuses
  ``owner_private`` ledger calls and ``is_owner=True`` share calls before sending HTTP.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from .config import Settings
from .models import Message
from .security import Rejected

log = logging.getLogger("hakimi")

_SCOPE_RE = re.compile(
    r"^[A-Za-z0-9_.-]{1,64}:[a-z][a-z0-9_]{0,47}:[A-Za-z0-9_.-]{1,64}:"
    r"(?:group|private):[A-Za-z0-9_.-]{1,128}$"
)
_TRANSIENT_HTTP_CODES = frozenset({429, 500, 502, 503, 504})


class MemoryServiceError(RuntimeError):
    """Structured non-2xx or transport error returned by ``hakimi-memory``."""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 0,
        transient: bool = False,
    ) -> None:
        super().__init__(code if not message else f"{code}: {message}")
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.transient = bool(transient)


class MemoryCircuitOpenError(MemoryServiceError):
    """Raised immediately when the circuit breaker is open to keep chat responsive."""

    def __init__(self, remaining_seconds: float) -> None:
        super().__init__(
            "memory_circuit_open",
            f"circuit open for {remaining_seconds:.1f}s",
            status_code=503,
            transient=True,
        )
        self.remaining_seconds = remaining_seconds


def canonical_session_scope(message: Message, namespace: str) -> str:
    """Build and validate canonical Zone 1 scope ``{ns}:{platform}:{bot}:{kind}:{conv}``."""
    parts = message.session_parts(namespace)
    scope = ":".join(str(p) for p in parts)
    if not _SCOPE_RE.fullmatch(scope):
        raise ValueError("invalid_session_scope")
    return scope


def _encode_path_segment(value: str) -> str:
    raw = str(value)
    if not raw or raw in {".", ".."}:
        raise ValueError("invalid_path_segment")
    return quote(raw, safe=":-_")


def _encode_vector_b64(raw: bytes | None) -> str | None:
    if not raw or not isinstance(raw, (bytes, bytearray, memoryview)):
        return None
    return base64.b64encode(bytes(raw)).decode("ascii")


def _build_self_experience_payload(
    *,
    source: str,
    topic: str,
    text: str,
    event_type: str = "experience",
    domain_scope: str = "",
    visibility_tier: str = "self_personal",
    raw_summary: str = "",
    category: str = "experience",
    tags: Sequence[str] = (),
    entities: Sequence[str] = (),
    participants: Sequence[str] = (),
    chat_highlights: Sequence[str] = (),
    public_summary: str | None = None,
    project_to_public: bool = True,
    tainted_by_owner: bool = False,
    lineage_id: str | None = None,
    dedupe_key: str | None = None,
    supersedes_topic: str | None = None,
    valid_from: float | None = None,
    valid_until: float | None = None,
    embedding: bytes | None = None,
    public_embedding: bytes | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    tier = "self_social" if visibility_tier == "self_social" else "self_personal"
    payload: dict[str, Any] = {
        "source": str(source or "hakimi_surf").strip()[:64] or "hakimi_surf",
        "event_type": str(event_type or "experience").strip()[:64] or "experience",
        "domain_scope": str(domain_scope or "").strip()[:128],
        "visibility_tier": tier,
        "topic": str(topic or "").strip()[:120] or "experience",
        "text": str(text or "").strip()[:2000],
        "raw_summary": str(raw_summary or "").strip()[:1000],
        "category": str(category or "experience").strip()[:32] or "experience",
        "tags": [str(item) for item in list(tags)[:16]],
        "entities": [str(item) for item in list(entities)[:24]],
        "participants": [str(item) for item in list(participants)[:32]],
        "chat_highlights": [str(item) for item in list(chat_highlights)[:32]],
        "public_summary": (
            str(public_summary).strip()[:600] if public_summary is not None else None
        ),
        "project_to_public": bool(project_to_public),
        "tainted_by_owner": bool(tainted_by_owner),
        "lineage_id": str(lineage_id).strip()[:128] if lineage_id else None,
        "dedupe_key": str(dedupe_key).strip()[:256] if dedupe_key else None,
        "supersedes_topic": (str(supersedes_topic).strip()[:120] if supersedes_topic else None),
        "valid_from": float(valid_from) if valid_from is not None else None,
        "valid_until": float(valid_until) if valid_until is not None else None,
        "now": float(now) if now is not None else None,
    }
    emb_b64 = _encode_vector_b64(embedding)
    if emb_b64 is not None:
        payload["embedding_b64"] = emb_b64
    pub_emb_b64 = _encode_vector_b64(public_embedding)
    if pub_emb_b64 is not None:
        payload["public_embedding_b64"] = pub_emb_b64
    return payload


def _build_self_recall_payload(
    query: str = "",
    *,
    caller_domain: str = "",
    include_all_domains: bool = False,
    categories: Sequence[str] | None = None,
    sources: Sequence[str] | None = None,
    limit: int = 6,
    query_vector: bytes | None = None,
    include_superseded: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "query": str(query or "")[:2000],
        "caller_domain": str(caller_domain or "").strip()[:128],
        "include_all_domains": bool(include_all_domains),
        "limit": max(1, min(int(limit), 50)),
        "include_superseded": bool(include_superseded),
    }
    if categories is not None:
        payload["categories"] = [str(item) for item in categories]
    if sources is not None:
        payload["sources"] = [str(item) for item in sources]
    qvec_b64 = _encode_vector_b64(query_vector)
    if qvec_b64 is not None:
        payload["query_vector_b64"] = qvec_b64
    if now is not None:
        payload["now"] = float(now)
    return payload


def _iso_utc_and_local_date(ts: float | None, tz_name: str) -> tuple[str | None, str | None]:
    if ts is None:
        return None, None
    dt_utc = datetime.fromtimestamp(float(ts), tz=UTC)
    iso_utc = dt_utc.isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        zone = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        zone = UTC
    local_date = dt_utc.astimezone(zone).date().isoformat()
    return iso_utc, local_date


def _parse_error_payload(resp: httpx.Response) -> tuple[str, str]:
    try:
        data = resp.json()
    except Exception:
        return f"http_{resp.status_code}", ""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or f"http_{resp.status_code}")
            msg = str(err.get("message") or "")
            return code, msg
        detail = data.get("detail")
        if isinstance(detail, str) and detail:
            return detail, ""
    return f"http_{resp.status_code}", ""


class _CircuitBreaker:
    """Bounded consecutive-failure circuit breaker with exponential cooldown."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        base_cooldown: float = 15.0,
        max_cooldown: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = max(1, int(failure_threshold))
        self._base_cooldown = max(1.0, float(base_cooldown))
        self._max_cooldown = max(self._base_cooldown, float(max_cooldown))
        self._clock = clock
        self._failures = 0
        self._trips = 0
        self._open_until = 0.0

    @property
    def consecutive_failures(self) -> int:
        return self._failures

    def remaining_open_seconds(self) -> float:
        rem = self._open_until - self._clock()
        return rem if rem > 0.0 else 0.0

    @property
    def is_open(self) -> bool:
        return self.remaining_open_seconds() > 0.0

    def check(self) -> None:
        rem = self.remaining_open_seconds()
        if rem > 0.0:
            raise MemoryCircuitOpenError(rem)

    def record_success(self) -> None:
        self._failures = 0
        self._trips = 0
        self._open_until = 0.0

    def record_transient_failure(self) -> None:
        self._failures += 1
        if self._failures >= self._threshold:
            self._trips += 1
            cooldown = min(self._max_cooldown, self._base_cooldown * (2 ** (self._trips - 1)))
            self._open_until = self._clock() + cooldown


class _ZoneHttpTransport:
    """Single-zone authenticated HTTP requester holding ONLY that zone's Bearer token."""

    __slots__ = (
        "_breaker",
        "_client_getter",
        "_compress_timeout",
        "_timeout",
        "_token",
        "_zone",
    )

    def __init__(
        self,
        *,
        zone: str,
        token: str,
        client_getter: Callable[[], httpx.AsyncClient],
        breaker: _CircuitBreaker,
        timeout: float,
        compress_timeout: float,
    ) -> None:
        self._zone = zone
        self._token = token
        self._client_getter = client_getter
        self._breaker = breaker
        self._timeout = float(timeout)
        self._compress_timeout = float(compress_timeout)

    @property
    def zone(self) -> str:
        return self._zone

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        request_timeout: float | None = None,
        bypass_breaker: bool = False,
    ) -> dict[str, Any]:
        if not self._token:
            raise MemoryServiceError("missing_zone_token", f"no token for zone {self._zone}")
        if not bypass_breaker:
            self._breaker.check()
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        req_timeout = self._timeout if request_timeout is None else float(request_timeout)
        client = self._client_getter()
        try:
            resp = await client.request(
                method,
                path,
                params=clean_params or None,
                json=json_body,
                headers=headers,
                timeout=req_timeout,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            self._breaker.record_transient_failure()
            raise MemoryServiceError(
                "memory_transport_error",
                type(exc).__name__,
                status_code=503,
                transient=True,
            ) from exc

        if 200 <= resp.status_code < 300:
            self._breaker.record_success()
            if not resp.content:
                return {}
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise MemoryServiceError(
                    "memory_invalid_json",
                    "non-JSON 2xx response",
                    status_code=resp.status_code,
                    transient=True,
                ) from exc
            return parsed if isinstance(parsed, dict) else {"data": parsed}

        code, msg = _parse_error_payload(resp)
        transient = resp.status_code in _TRANSIENT_HTTP_CODES
        # Upstream LLM provider hiccups during /compress still mean hakimi-memory itself is alive;
        # do not trip the shared circuit breaker and black out local SQLite reads/writes.
        if transient and not (resp.status_code == 503 and code == "provider_unavailable"):
            self._breaker.record_transient_failure()
        raise MemoryServiceError(code, msg, status_code=resp.status_code, transient=transient)


class Zone2OwnerClient:
    """Zone 2 (``owner_private``) client holding ONLY ``owner_token``."""

    def __init__(
        self,
        transport: _ZoneHttpTransport,
        *,
        timezone_name: str = "Asia/Shanghai",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = transport
        self._tz_name = timezone_name
        self._clock = clock
        self._status_cache: tuple[float, dict[str, Any]] | None = None

    @property
    def zone(self) -> str:
        return "owner"

    async def status(
        self,
        *,
        use_cache: bool = False,
        cache_ttl: float = 30.0,
        bypass_breaker: bool = False,
    ) -> dict[str, Any]:
        now_mono = self._clock()
        if (
            use_cache
            and self._status_cache is not None
            and (now_mono - self._status_cache[0]) < cache_ttl
        ):
            return dict(self._status_cache[1])
        data = await self._http.request_json("GET", "/v1/status", bypass_breaker=bypass_breaker)
        self._status_cache = (now_mono, data)
        return dict(data)

    async def desktop_activity(self, *, cache_ttl: float = 30.0) -> dict[str, Any]:
        """Return latest Antigravity desktop/cloud activity from Zone 2 status."""
        try:
            st = await self.status(use_cache=True, cache_ttl=cache_ttl)
        except MemoryServiceError:
            return {
                "enabled": True,
                "latest_timestamp": 0.0,
                "latest_iso": "",
                "latest_tag": "",
            }
        activity = st.get("client_activity")
        if not isinstance(activity, dict):
            return {
                "enabled": True,
                "latest_timestamp": 0.0,
                "latest_iso": "",
                "latest_tag": "",
            }
        best_ts = 0.0
        best_iso = ""
        best_tag = ""
        for key in ("antigravity_mac", "antigravity_cloud"):
            item = activity.get(key)
            if not isinstance(item, dict):
                continue
            ts = float(item.get("latest_timestamp") or 0.0)
            if ts > best_ts:
                best_ts = ts
                best_iso = str(item.get("latest_iso") or "")
                best_tag = str(item.get("latest_tag") or "")
        return {
            "enabled": True,
            "latest_timestamp": best_ts,
            "latest_iso": best_iso,
            "latest_tag": best_tag,
        }

    async def session_context(
        self,
        *,
        client: str = "qq_private",
        max_chars: int = 12000,
        max_notebook_chars: int = 4000,
        recent_limit: int = 12,
        include_resonance: bool = True,
        include_world_highlights: bool = True,
        query: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "client": client,
            "max_chars": max_chars,
            "max_notebook_chars": max_notebook_chars,
            "recent_limit": recent_limit,
            "include_resonance": str(bool(include_resonance)).lower(),
            "include_world_highlights": str(bool(include_world_highlights)).lower(),
        }
        if query and query.strip():
            params["query"] = query.strip()[:500]
        return await self._http.request_json("GET", "/v1/session-context", params=params)

    async def record_event(
        self,
        *,
        dedupe_key: str,
        source_client: str,
        conversation_id: str,
        user_text: str,
        assistant_text: str,
        tag: str = "",
        now: float | None = None,
        metadata: dict[str, Any] | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        iso_utc, local_date = _iso_utc_and_local_date(now, self._tz_name)
        payload: dict[str, Any] = {
            "dedupe_key": dedupe_key,
            "source_client": source_client,
            "conversation_id": conversation_id,
            "tag": tag,
            "dialogue": {
                "user": user_text,
                "assistant": assistant_text,
            },
        }
        if event_id:
            payload["id"] = event_id
        if iso_utc:
            payload["timestamp_utc"] = iso_utc
        if local_date:
            payload["local_date"] = local_date
        if metadata:
            payload["metadata"] = metadata
        self._status_cache = None
        return await self._http.request_json("POST", "/v1/events", json_body=payload)

    async def record_fact(
        self,
        *,
        source: str,
        topic: str,
        text: str,
        category: str = "event",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        links: Sequence[dict[str, Any]] = (),
        evidence_event_ids: Sequence[str] = (),
        valid_from: float | None = None,
        valid_until: float | None = None,
        supersedes_topic: str | None = None,
        supersede_id: str | None = None,
        dedupe_key: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        clean_topic = str(topic or "").strip()[:80] or "fact"
        payload: dict[str, Any] = {
            "source": str(source or "hakimi_surf").strip()[:64] or "hakimi_surf",
            "topic": clean_topic,
            "text": str(text or "").strip()[:600],
            "category": str(category or "event").strip()[:32] or "event",
            "tags": list(tags)[:8],
            "entities": list(entities)[:16],
            "links": list(links)[:16],
            "evidence_event_ids": list(evidence_event_ids)[:64],
            "valid_from": valid_from,
            "valid_until": valid_until,
            "supersedes_topic": (str(supersedes_topic).strip()[:80] if supersedes_topic else None),
            "supersede_id": str(supersede_id).strip()[:64] if supersede_id else None,
            "dedupe_key": str(dedupe_key).strip()[:128] if dedupe_key else None,
            "now": now,
        }
        self._status_cache = None
        return await self._http.request_json("POST", "/v1/facts", json_body=payload)

    async def recall(
        self,
        query: str,
        *,
        limit: int = 8,
        layers: Sequence[str] | None = None,
        source_clients: Sequence[str] | None = None,
        time_range: dict[str, Any] | None = None,
        include_superseded: bool = False,
        expand_hops: int = 1,
        include_raw_evidence: bool = False,
        query_vector: bytes | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "query": str(query or "")[:2000],
            "limit": max(1, min(int(limit), 50)),
            "include_superseded": bool(include_superseded),
            "expand_hops": max(0, min(int(expand_hops), 1)),
            "include_raw_evidence": bool(include_raw_evidence),
        }
        if layers is not None:
            payload["layers"] = list(layers)
        if source_clients is not None:
            payload["source_clients"] = list(source_clients)
        if time_range is not None:
            payload["time_range"] = time_range
        qvec_b64 = _encode_vector_b64(query_vector)
        if qvec_b64 is not None:
            payload["query_vector_b64"] = qvec_b64
        if now is not None:
            payload["now"] = float(now)
        return await self._http.request_json("POST", "/v1/recall", json_body=payload)

    async def recall_self(
        self,
        query: str = "",
        *,
        caller_domain: str = "",
        include_all_domains: bool = True,
        categories: Sequence[str] | None = None,
        sources: Sequence[str] | None = None,
        limit: int = 4,
        query_vector: bytes | None = None,
        include_superseded: bool = False,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Recall independent Self experiences via Owner-authorized ``POST /v1/self/recall``."""
        payload = _build_self_recall_payload(
            query,
            caller_domain=caller_domain,
            include_all_domains=include_all_domains,
            categories=categories,
            sources=sources,
            limit=limit,
            query_vector=query_vector,
            include_superseded=include_superseded,
            now=now,
        )
        resp = await self._http.request_json("POST", "/v1/self/recall", json_body=payload)
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []

    async def record_self_experience(
        self,
        *,
        source: str,
        topic: str,
        text: str,
        event_type: str = "experience",
        domain_scope: str = "",
        visibility_tier: str = "self_personal",
        raw_summary: str = "",
        category: str = "experience",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        participants: Sequence[str] = (),
        chat_highlights: Sequence[str] = (),
        public_summary: str | None = None,
        project_to_public: bool = True,
        tainted_by_owner: bool = False,
        lineage_id: str | None = None,
        dedupe_key: str | None = None,
        supersedes_topic: str | None = None,
        valid_from: float | None = None,
        valid_until: float | None = None,
        embedding: bytes | None = None,
        public_embedding: bytes | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Fallback writer for ``POST /v1/self/experiences`` when only ``owner_token`` is set."""
        payload = _build_self_experience_payload(
            source=source,
            topic=topic,
            text=text,
            event_type=event_type,
            domain_scope=domain_scope,
            visibility_tier=visibility_tier,
            raw_summary=raw_summary,
            category=category,
            tags=tags,
            entities=entities,
            participants=participants,
            chat_highlights=chat_highlights,
            public_summary=public_summary,
            project_to_public=project_to_public,
            tainted_by_owner=tainted_by_owner,
            lineage_id=lineage_id,
            dedupe_key=dedupe_key,
            supersedes_topic=supersedes_topic,
            valid_from=valid_from,
            valid_until=valid_until,
            embedding=embedding,
            public_embedding=public_embedding,
            now=now,
        )
        self._status_cache = None
        return await self._http.request_json("POST", "/v1/self/experiences", json_body=payload)

    async def probe_resonance(
        self,
        query_text: str,
        *,
        query_vector: bytes | None = None,
        limit: int = 3,
        min_score: float = 0.35,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "query_text": str(query_text or ""),
            "limit": max(1, min(int(limit), 10)),
            "min_score": float(min_score),
        }
        qvec_b64 = _encode_vector_b64(query_vector)
        if qvec_b64 is not None:
            payload["query_vector_b64"] = qvec_b64
        if now is not None:
            payload["now"] = float(now)
        resp = await self._http.request_json("POST", "/v1/resonance/probe", json_body=payload)
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []

    async def get_notebook(
        self, *, section: str | None = None, tag: str | None = None
    ) -> dict[str, Any]:
        return await self._http.request_json(
            "GET", "/v1/notebook", params={"section": section, "tag": tag}
        )

    async def post_ledger(
        self,
        *,
        source_module: str,
        event_type: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        target_module: str = "",
        dedupe_key: str | None = None,
        due_at: float | None = None,
        ttl_seconds: float = 3 * 86400.0,
        visibility: str = "owner_private",
        now: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "source_module": str(source_module)[:64],
            "event_type": str(event_type)[:64],
            "summary": str(summary)[:400],
            "payload": payload or {},
            "target_module": str(target_module or "")[:64],
            "dedupe_key": str(dedupe_key)[:128] if dedupe_key is not None else None,
            "due_at": due_at,
            "ttl_seconds": float(ttl_seconds),
            "visibility": visibility,
            "now": now,
        }
        return await self._http.request_json("POST", "/v1/world/ledger", json_body=body)

    async def read_ledger(
        self,
        *,
        source_module: str | None = None,
        target_module: str | None = None,
        event_type: str | None = None,
        include_owner_private: bool = True,
        only_due: bool = False,
        include_settled: bool = False,
        limit: int = 20,
        now: float | None = None,
    ) -> dict[str, Any]:
        params = {
            "source_module": source_module,
            "target_module": target_module,
            "event_type": event_type,
            "include_owner_private": str(bool(include_owner_private)).lower(),
            "only_due": str(bool(only_due)).lower(),
            "include_settled": str(bool(include_settled)).lower(),
            "limit": max(1, min(int(limit), 50)),
            "now": float(now) if now is not None else None,
        }
        return await self._http.request_json("GET", "/v1/world/ledger", params=params)

    async def consume_ledger(
        self,
        event_id_or_key: str,
        *,
        consumer: str = "",
        allow_owner_private: bool = True,
        allowed_sources: Sequence[str] | set[str] | frozenset[str] | None = None,
        now: float | None = None,
    ) -> bool:
        body: dict[str, Any] = {
            "consumer": consumer,
            "allow_owner_private": bool(allow_owner_private),
            "allowed_sources": sorted(allowed_sources) if allowed_sources is not None else None,
            "now": float(now) if now is not None else None,
        }
        resp = await self._http.request_json(
            "POST",
            f"/v1/world/ledger/{_encode_path_segment(event_id_or_key)}/consume",
            json_body=body,
        )
        return bool(resp.get("consumed", False))

    async def list_public_interactions(
        self,
        *,
        platform: str | None = None,
        bot_id: str | None = None,
        limit: int = 15,
        max_age_seconds: int = 43200,
    ) -> list[dict[str, Any]]:
        resp = await self._http.request_json(
            "GET",
            "/v1/world/public-interactions",
            params={
                "platform": platform,
                "bot_id": bot_id,
                "limit": max(1, min(int(limit), 100)),
                "max_age_seconds": max(60, int(max_age_seconds)),
            },
        )
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []

    async def upsert_pending_share(self, share: dict[str, Any]) -> dict[str, Any]:
        body = {**share, "is_owner": True}
        return await self._http.request_json("POST", "/v1/world/pending-shares", json_body=body)

    async def list_pending_shares(
        self,
        *,
        target_scope: str | None = None,
        status: str = "pending",
        source_event_ids: Sequence[str] | None = None,
        limit: int = 20,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "target_scope": target_scope,
            "is_owner": "true",
            "status": status,
            "limit": max(1, min(int(limit), 50)),
            "now": float(now) if now is not None else None,
        }
        if source_event_ids:
            params["source_event_ids"] = ",".join(str(x) for x in source_event_ids if x)
        resp = await self._http.request_json("GET", "/v1/world/pending-shares", params=params)
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []

    async def update_pending_share(
        self,
        share_id: str,
        *,
        status: str,
        delivered_at: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "status": status,
            "is_owner": True,
        }
        if delivered_at is not None:
            body["delivered_at"] = float(delivered_at)
        return await self._http.request_json(
            "PATCH",
            f"/v1/world/pending-shares/{_encode_path_segment(share_id)}",
            json_body=body,
        )

    async def post_engagement(
        self,
        target_scope: str,
        *,
        action: str,
        now: float,
        boost_step: float = 0.0,
    ) -> dict[str, Any]:
        return await self._http.request_json(
            "POST",
            f"/v1/world/engagement/{_encode_path_segment(target_scope)}",
            json_body={
                "action": action,
                "is_owner": True,
                "now": float(now),
                "boost_step": float(boost_step),
            },
        )


class ZoneSSelfClient:
    """Zone S (independent Self) client holding ONLY ``self_token`` (NEVER ``owner_token``)."""

    def __init__(self, transport: _ZoneHttpTransport) -> None:
        self._http = transport

    @property
    def zone(self) -> str:
        return "self"

    async def status(self) -> dict[str, Any]:
        return await self._http.request_json("GET", "/v1/self/status")

    async def record_experience(
        self,
        *,
        source: str,
        topic: str,
        text: str,
        event_type: str = "experience",
        domain_scope: str = "",
        visibility_tier: str = "self_personal",
        raw_summary: str = "",
        category: str = "experience",
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        participants: Sequence[str] = (),
        chat_highlights: Sequence[str] = (),
        public_summary: str | None = None,
        project_to_public: bool = True,
        tainted_by_owner: bool = False,
        lineage_id: str | None = None,
        dedupe_key: str | None = None,
        supersedes_topic: str | None = None,
        valid_from: float | None = None,
        valid_until: float | None = None,
        embedding: bytes | None = None,
        public_embedding: bytes | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        payload = _build_self_experience_payload(
            source=source,
            topic=topic,
            text=text,
            event_type=event_type,
            domain_scope=domain_scope,
            visibility_tier=visibility_tier,
            raw_summary=raw_summary,
            category=category,
            tags=tags,
            entities=entities,
            participants=participants,
            chat_highlights=chat_highlights,
            public_summary=public_summary,
            project_to_public=project_to_public,
            tainted_by_owner=tainted_by_owner,
            lineage_id=lineage_id,
            dedupe_key=dedupe_key,
            supersedes_topic=supersedes_topic,
            valid_from=valid_from,
            valid_until=valid_until,
            embedding=embedding,
            public_embedding=public_embedding,
            now=now,
        )
        return await self._http.request_json("POST", "/v1/self/experiences", json_body=payload)

    async def recall(
        self,
        query: str = "",
        *,
        caller_domain: str = "",
        include_all_domains: bool = False,
        categories: Sequence[str] | None = None,
        sources: Sequence[str] | None = None,
        limit: int = 6,
        query_vector: bytes | None = None,
        include_superseded: bool = False,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        payload = _build_self_recall_payload(
            query,
            caller_domain=caller_domain,
            include_all_domains=include_all_domains,
            categories=categories,
            sources=sources,
            limit=limit,
            query_vector=query_vector,
            include_superseded=include_superseded,
            now=now,
        )
        resp = await self._http.request_json("POST", "/v1/self/recall", json_body=payload)
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []


class Zone1SessionClient:
    """Zone 1 (per-session) client holding ONLY ``session_token`` (NEVER ``owner_token``)."""

    def __init__(self, transport: _ZoneHttpTransport) -> None:
        self._http = transport

    @property
    def zone(self) -> str:
        return "session"

    @staticmethod
    def _validate_scope(scope: str) -> tuple[str, dict[str, str]]:
        if not isinstance(scope, str) or not _SCOPE_RE.fullmatch(scope):
            raise ValueError("invalid_session_scope")
        return _encode_path_segment(scope), {"X-Hakimi-Session-Scope": scope}

    async def status(self) -> dict[str, Any]:
        return await self._http.request_json("GET", "/v1/status")

    async def prefetch(
        self,
        scope: str,
        *,
        query: str = "",
        user_id: str,
        bot_id: str = "",
        related_user_ids: Sequence[str] = (),
        recall: bool = False,
        allow_dual_profile: bool = True,
        query_vector: bytes | None = None,
        limit: int = 3,
    ) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        body: dict[str, Any] = {
            "query": str(query or ""),
            "user_id": str(user_id),
            "bot_id": str(bot_id or ""),
            "related_user_ids": list(related_user_ids),
            "recall": bool(recall),
            "allow_dual_profile": bool(allow_dual_profile),
            "limit": max(1, min(int(limit), 10)),
        }
        qvec_b64 = _encode_vector_b64(query_vector)
        if qvec_b64 is not None:
            body["query_vector_b64"] = qvec_b64
        return await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/prefetch",
            json_body=body,
            extra_headers=headers,
        )

    async def probe_resonance(
        self,
        scope: str,
        *,
        query_text: str,
        query_vector: bytes | None = None,
        limit: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        seg, headers = self._validate_scope(scope)
        body: dict[str, Any] = {
            "query_text": str(query_text or ""),
            "limit": max(1, min(int(limit), 10)),
        }
        qvec_b64 = _encode_vector_b64(query_vector)
        if qvec_b64 is not None:
            body["query_vector_b64"] = qvec_b64
        if now is not None:
            body["now"] = float(now)
        resp = await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/probe-resonance",
            json_body=body,
            extra_headers=headers,
        )
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []

    async def record_chronicle(
        self,
        scope: str,
        *,
        topic: str,
        text: str,
        category: str = "event",
        tags: Sequence[str] = (),
        source_id: str = "",
        created_at: float | None = None,
        embedding: bytes | None = None,
    ) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        body: dict[str, Any] = {
            "topic": topic,
            "text": text,
            "category": category,
            "tags": list(tags),
            "source_id": source_id,
        }
        if created_at is not None:
            body["created_at"] = float(created_at)
        emb_b64 = _encode_vector_b64(embedding)
        if emb_b64 is not None:
            body["embedding_b64"] = emb_b64
        return await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/chronicles",
            json_body=body,
            extra_headers=headers,
        )

    async def append_slice(
        self,
        scope: str,
        *,
        slice_id: str | None = None,
        epoch: int,
        first_seq: int,
        last_seq: int,
        kind: str,
        messages: Sequence[dict[str, Any]],
        created_at: float | None = None,
    ) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        body: dict[str, Any] = {
            "epoch": int(epoch),
            "first_seq": int(first_seq),
            "last_seq": int(last_seq),
            "kind": str(kind),
            "messages": list(messages),
        }
        if slice_id:
            body["id"] = str(slice_id)
        if created_at is not None:
            body["created_at"] = float(created_at)
        return await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/slices",
            json_body=body,
            extra_headers=headers,
        )

    async def compress(
        self,
        scope: str,
        *,
        force: bool = False,
        retry_failed: bool = False,
        include_unconfirmed: bool = False,
        max_batches: int | None = None,
        epoch: int | None = None,
        messages: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        body: dict[str, Any] = {
            "force": bool(force),
            "retry_failed": bool(retry_failed),
        }
        if include_unconfirmed:
            body["include_unconfirmed"] = True
        if max_batches is not None:
            body["max_batches"] = max(1, min(int(max_batches), 20))
        if epoch is not None:
            body["epoch"] = int(epoch)
        if messages is not None:
            body["messages"] = list(messages)
        return await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/compress",
            json_body=body,
            extra_headers=headers,
            request_timeout=self._http._compress_timeout,
        )

    async def view(self, scope: str, *, query: str = "") -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        params = {"query": query} if query else None
        return await self._http.request_json(
            "GET",
            f"/v1/sessions/{seg}/view",
            params=params,
            extra_headers=headers,
        )

    async def stats(self, scope: str) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        return await self._http.request_json(
            "GET",
            f"/v1/sessions/{seg}/stats",
            extra_headers=headers,
        )

    async def edit_entries(
        self,
        scope: str,
        *,
        version: int,
        edits: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        normalized_edits = [
            {
                "id": str(item.get("id") or "")[:80],
                "action": str(item.get("action") or ""),
                "text": str(item.get("text") or "")[:500],
                "expires": max(0.0, float(item.get("expires") or 0.0)),
            }
            for item in edits
            if isinstance(item, dict)
        ]
        try:
            return await self._http.request_json(
                "PUT",
                f"/v1/sessions/{seg}/entries",
                json_body={"version": int(version), "edits": normalized_edits},
                extra_headers=headers,
            )
        except MemoryServiceError as exc:
            if exc.status_code == 409 or exc.code in {"session_changed", "version_conflict"}:
                raise Rejected("session_changed") from None
            if exc.status_code == 422:
                raise Rejected("memory_entry_invalid") from None
            raise

    async def set_enabled(self, scope: str, enabled: bool) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        return await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/enable",
            json_body={"enabled": bool(enabled)},
            extra_headers=headers,
        )

    async def clear(self, scope: str, *, epoch: int | None = None) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        body: dict[str, Any] = {}
        if epoch is not None:
            body["epoch"] = int(epoch)
        return await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/clear",
            json_body=body,
            extra_headers=headers,
        )

    async def prune(
        self,
        scope: str,
        *,
        cold_slice_days: int | None = None,
        soft_delete_days: int = 30,
        locked_tombstone_days: int = 90,
        now: float | None = None,
    ) -> dict[str, Any]:
        seg, headers = self._validate_scope(scope)
        body: dict[str, Any] = {
            "soft_delete_days": int(soft_delete_days),
            "locked_tombstone_days": int(locked_tombstone_days),
        }
        if cold_slice_days is not None:
            body["cold_slice_days"] = max(0, int(cold_slice_days))
        if now is not None:
            body["now"] = float(now)
        return await self._http.request_json(
            "POST",
            f"/v1/sessions/{seg}/prune",
            json_body=body,
            extra_headers=headers,
        )


class Zone0WorldClient:
    """Zone 0 (``public_world``) client holding ONLY ``world_token`` (NEVER ``owner_token``)."""

    def __init__(self, transport: _ZoneHttpTransport) -> None:
        self._http = transport

    @property
    def zone(self) -> str:
        return "world"

    async def status(self) -> dict[str, Any]:
        return await self._http.request_json("GET", "/v1/status")

    async def post_ledger(
        self,
        *,
        source_module: str,
        event_type: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        target_module: str = "",
        dedupe_key: str | None = None,
        due_at: float | None = None,
        ttl_seconds: float = 3 * 86400.0,
        visibility: str = "public",
        now: float | None = None,
    ) -> dict[str, Any]:
        if visibility != "public":
            raise PermissionError("world_client_owner_private_forbidden")
        body: dict[str, Any] = {
            "source_module": str(source_module)[:64],
            "event_type": str(event_type)[:64],
            "summary": str(summary)[:400],
            "payload": payload or {},
            "target_module": str(target_module or "")[:64],
            "dedupe_key": str(dedupe_key)[:128] if dedupe_key is not None else None,
            "due_at": due_at,
            "ttl_seconds": float(ttl_seconds),
            "visibility": "public",
            "now": now,
        }
        return await self._http.request_json("POST", "/v1/world/ledger", json_body=body)

    async def read_ledger(
        self,
        *,
        source_module: str | None = None,
        target_module: str | None = None,
        event_type: str | None = None,
        only_due: bool = False,
        include_settled: bool = False,
        limit: int = 20,
        now: float | None = None,
    ) -> dict[str, Any]:
        params = {
            "source_module": source_module,
            "target_module": target_module,
            "event_type": event_type,
            "include_owner_private": "false",
            "only_due": str(bool(only_due)).lower(),
            "include_settled": str(bool(include_settled)).lower(),
            "limit": max(1, min(int(limit), 50)),
            "now": float(now) if now is not None else None,
        }
        return await self._http.request_json("GET", "/v1/world/ledger", params=params)

    async def consume_ledger(
        self,
        event_id_or_key: str,
        *,
        consumer: str = "",
        allowed_sources: Sequence[str] | set[str] | frozenset[str] | None = None,
        now: float | None = None,
    ) -> bool:
        body: dict[str, Any] = {
            "consumer": consumer,
            "allow_owner_private": False,
            "allowed_sources": sorted(allowed_sources) if allowed_sources is not None else None,
            "now": float(now) if now is not None else None,
        }
        resp = await self._http.request_json(
            "POST",
            f"/v1/world/ledger/{_encode_path_segment(event_id_or_key)}/consume",
            json_body=body,
        )
        return bool(resp.get("consumed", False))

    async def record_public_interaction(
        self,
        *,
        reply_id: str,
        scope: str,
        expected_epoch: int,
        group_name: str,
        platform: str,
        bot_id: str,
        speakers: Sequence[dict[str, Any]],
        bot_reply: str,
        message: dict[str, Any] | None = None,
        created_at: float | None = None,
    ) -> bool:
        body: dict[str, Any] = {
            "reply_id": str(reply_id)[:128],
            "scope": str(scope)[:256],
            "expected_epoch": max(0, int(expected_epoch)),
            "group_name": str(group_name or "")[:120],
            "platform": str(platform)[:48],
            "bot_id": str(bot_id)[:64],
            "speakers": list(speakers)[:16],
            "bot_reply": str(bot_reply or "")[:800],
            "message": message or {},
        }
        if created_at is not None:
            body["created_at"] = float(created_at)
        resp = await self._http.request_json(
            "POST", "/v1/world/public-interactions", json_body=body
        )
        return bool(resp.get("recorded", False))

    async def list_public_interactions(
        self,
        *,
        platform: str | None = None,
        bot_id: str | None = None,
        limit: int = 15,
        max_age_seconds: int = 43200,
    ) -> list[dict[str, Any]]:
        resp = await self._http.request_json(
            "GET",
            "/v1/world/public-interactions",
            params={
                "platform": platform,
                "bot_id": bot_id,
                "limit": max(1, min(int(limit), 100)),
                "max_age_seconds": max(60, int(max_age_seconds)),
            },
        )
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []

    async def clear_public_interactions(self, scope: str, *, epoch: int) -> dict[str, Any]:
        return await self._http.request_json(
            "DELETE",
            f"/v1/world/public-interactions/{_encode_path_segment(scope)}",
            params={"epoch": int(epoch)},
        )

    async def upsert_pending_share(self, share: dict[str, Any]) -> dict[str, Any]:
        if share.get("is_owner"):
            raise PermissionError("world_client_owner_share_forbidden")
        body = {**share, "is_owner": False}
        return await self._http.request_json("POST", "/v1/world/pending-shares", json_body=body)

    async def list_pending_shares(
        self,
        *,
        target_scope: str | None = None,
        status: str = "pending",
        source_event_ids: Sequence[str] | None = None,
        limit: int = 20,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "target_scope": target_scope,
            "is_owner": "false",
            "status": status,
            "limit": max(1, min(int(limit), 50)),
            "now": float(now) if now is not None else None,
        }
        if source_event_ids:
            params["source_event_ids"] = ",".join(str(x) for x in source_event_ids if x)
        resp = await self._http.request_json("GET", "/v1/world/pending-shares", params=params)
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []

    async def update_pending_share(
        self,
        share_id: str,
        *,
        status: str,
        delivered_at: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "status": status,
            "is_owner": False,
        }
        if delivered_at is not None:
            body["delivered_at"] = float(delivered_at)
        return await self._http.request_json(
            "PATCH",
            f"/v1/world/pending-shares/{_encode_path_segment(share_id)}",
            json_body=body,
        )

    async def post_engagement(
        self,
        target_scope: str,
        *,
        action: str,
        now: float,
        boost_step: float = 0.0,
    ) -> dict[str, Any]:
        return await self._http.request_json(
            "POST",
            f"/v1/world/engagement/{_encode_path_segment(target_scope)}",
            json_body={
                "action": action,
                "is_owner": False,
                "now": float(now),
                "boost_step": float(boost_step),
            },
        )

    async def record_world_event(
        self,
        *,
        source: str,
        event_type: str,
        topic: str,
        summary: str,
        tags: Sequence[str] = (),
        entities: Sequence[str] = (),
        metadata: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        ttl_seconds: float = 7 * 86400.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "source": str(source or "hakimi_surf")[:64],
            "event_type": str(event_type or "world_event")[:64],
            "topic": str(topic or "")[:120],
            "summary": str(summary or "")[:600],
            "tags": list(tags)[:8],
            "entities": list(entities)[:16],
            "metadata": metadata or {},
            "dedupe_key": str(dedupe_key)[:128] if dedupe_key is not None else None,
            "ttl_seconds": float(ttl_seconds),
            "now": float(now) if now is not None else None,
        }
        return await self._http.request_json("POST", "/v1/world/events", json_body=body)

    async def recall_public_experiences(
        self,
        query: str = "",
        *,
        sources: Sequence[str] | None = None,
        limit: int = 4,
        query_vector: bytes | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {
            "query": str(query or "")[:2000],
            "limit": max(1, min(int(limit), 50)),
        }
        if sources is not None:
            body["sources"] = [str(item) for item in sources]
        qvec_b64 = _encode_vector_b64(query_vector)
        if qvec_b64 is not None:
            body["query_vector_b64"] = qvec_b64
        if now is not None:
            body["now"] = float(now)
        resp = await self._http.request_json("POST", "/v1/world/experiences/recall", json_body=body)
        items = resp.get("items")
        return list(items) if isinstance(items, list) else []


class MemoryServiceClient:
    """Connection-pooled root manager handing out physically isolated zone facades."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        failure_threshold: int = 3,
        base_cooldown: float = 15.0,
        max_cooldown: float = 60.0,
    ) -> None:
        self.s = settings
        self.base_url = str(getattr(settings, "memory_service_url", "") or "").rstrip("/")
        self._transport = transport
        self._clock = clock
        self._timeout = float(getattr(settings, "memory_timeout_seconds", 3.0) or 3.0)
        self._compress_timeout = float(
            getattr(settings, "memory_compress_timeout_seconds", 45.0) or 45.0
        )
        self._breaker = _CircuitBreaker(
            failure_threshold=failure_threshold,
            base_cooldown=base_cooldown,
            max_cooldown=max_cooldown,
            clock=clock,
        )
        self._client: httpx.AsyncClient | None = None

        owner_tok = settings.memory_owner_token.get_secret_value().strip()
        raw_self_tok = getattr(settings, "memory_self_token", None)
        self_tok = (
            raw_self_tok.get_secret_value().strip()
            if hasattr(raw_self_tok, "get_secret_value")
            else str(raw_self_tok or "").strip()
        )
        session_tok = settings.memory_session_token.get_secret_value().strip()
        world_tok = settings.memory_world_token.get_secret_value().strip()

        self._owner_configured = bool(self.base_url and owner_tok)
        self._self_configured = bool(self.base_url and self_tok)
        self._session_configured = bool(self.base_url and session_tok)
        self._world_configured = bool(self.base_url and world_tok)

        self._owner_facade: Zone2OwnerClient | None = (
            Zone2OwnerClient(
                _ZoneHttpTransport(
                    zone="owner",
                    token=owner_tok,
                    client_getter=self._ensure_client,
                    breaker=self._breaker,
                    timeout=self._timeout,
                    compress_timeout=self._compress_timeout,
                ),
                timezone_name=settings.bot_timezone,
                clock=clock,
            )
            if self._owner_configured
            else None
        )
        self._self_facade: ZoneSSelfClient | None = (
            ZoneSSelfClient(
                _ZoneHttpTransport(
                    zone="self",
                    token=self_tok,
                    client_getter=self._ensure_client,
                    breaker=self._breaker,
                    timeout=self._timeout,
                    compress_timeout=self._compress_timeout,
                )
            )
            if self._self_configured
            else None
        )
        self._session_facade: Zone1SessionClient | None = (
            Zone1SessionClient(
                _ZoneHttpTransport(
                    zone="session",
                    token=session_tok,
                    client_getter=self._ensure_client,
                    breaker=self._breaker,
                    timeout=self._timeout,
                    compress_timeout=self._compress_timeout,
                )
            )
            if self._session_configured
            else None
        )
        self._world_facade: Zone0WorldClient | None = (
            Zone0WorldClient(
                _ZoneHttpTransport(
                    zone="world",
                    token=world_tok,
                    client_getter=self._ensure_client,
                    breaker=self._breaker,
                    timeout=self._timeout,
                    compress_timeout=self._compress_timeout,
                )
            )
            if self._world_configured
            else None
        )

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    @property
    def owner_enabled(self) -> bool:
        return self._owner_facade is not None

    @property
    def self_enabled(self) -> bool:
        return self._self_facade is not None

    @property
    def session_enabled(self) -> bool:
        return self._session_facade is not None

    @property
    def world_enabled(self) -> bool:
        return self._world_facade is not None

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            kwargs: dict[str, Any] = {
                "base_url": self.base_url,
                "trust_env": False,
                "follow_redirects": False,
                "limits": httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=30.0,
                ),
                "timeout": httpx.Timeout(
                    connect=min(1.5, self._timeout),
                    read=self._timeout,
                    write=self._timeout,
                    pool=min(1.5, self._timeout),
                ),
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    def self_client(self) -> ZoneSSelfClient | None:
        """Return the Zone S independent Self facade (holds ONLY ``self_token``)."""
        return self._self_facade

    def session_client(self) -> Zone1SessionClient | None:
        """Return the Zone 1 session facade (holds ONLY ``session_token``)."""
        return self._session_facade

    def world_client(self) -> Zone0WorldClient | None:
        """Return the Zone 0 world facade (holds ONLY ``world_token``)."""
        return self._world_facade

    def owner_client(
        self,
        cap: Any = None,
        *,
        system_trusted: bool = False,
    ) -> Zone2OwnerClient | None:
        """Return the Zone 2 owner facade ONLY for verified private-owner capability or kernel."""
        if cap is not None:
            if not (
                bool(getattr(cap, "is_owner", False))
                and bool(getattr(cap, "is_private", False))
                and bool(getattr(cap, "can_read_owner_private", False))
                and bool(getattr(cap, "can_write_owner_private", False))
            ):
                raise PermissionError("owner_zone_forbidden")
            return self._owner_facade
        if not system_trusted:
            raise PermissionError("owner_zone_capability_required")
        return self._owner_facade

    async def healthz(self, *, probe_timeout: float = 1.5) -> dict[str, Any] | None:
        """Unauthenticated fast liveness probe against ``GET /v1/healthz``."""
        if not self.enabled:
            return None
        try:
            resp = await self._ensure_client().get(
                "/v1/healthz",
                headers={"Accept": "application/json"},
                timeout=float(probe_timeout),
            )
        except (httpx.TimeoutException, httpx.TransportError):
            return None
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def diagnostics(self) -> dict[str, Any]:
        """Non-secret operational diagnostics for /admin views."""
        return {
            "enabled": self.enabled,
            "url": self.base_url if self.enabled else "",
            "circuit_open": self._breaker.is_open,
            "circuit_remaining_seconds": round(self._breaker.remaining_open_seconds(), 1),
            "consecutive_failures": self._breaker.consecutive_failures,
            "zones": {
                "owner": {"configured": self._owner_configured},
                "self": {"configured": self._self_configured},
                "session": {"configured": self._session_configured},
                "world": {"configured": self._world_configured},
            },
        }

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None


__all__ = [
    "MemoryCircuitOpenError",
    "MemoryServiceClient",
    "MemoryServiceError",
    "Zone0WorldClient",
    "Zone1SessionClient",
    "Zone2OwnerClient",
    "ZoneSSelfClient",
    "canonical_session_scope",
]
