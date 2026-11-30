"""Bounded HTTP JSON response helpers shared across remote Hakimi plugins.

Keep this module free of ``hakimi.*`` imports and hard runtime ``httpx`` imports
so lightweight plugin containers without ``httpx`` (such as ``doc_render``) can
still import ``hakimi_plugin_sdk`` safely.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx


class BoundedHttpError(Exception):
    """Constant-code bounded HTTP / JSON response error."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


async def read_bounded_json_response(
    response: httpx.Response,
    *,
    max_bytes: int = 1_048_576,
    reader: Callable[[httpx.Response], Awaitable[bytes]] | None = None,
    error_cls: Callable[[str], Exception] = BoundedHttpError,
    too_large_code: str = "upstream_body_too_large",
    invalid_shape_code: str = "upstream_invalid_shape",
    invalid_json_code: str | None = None,
) -> dict[str, Any]:
    """Read and decode a single JSON object from an ``httpx.Response`` up to ``max_bytes``.

    When ``reader`` is supplied (for example, an SSRF/compression-bomb-guarded
    body reader), it is awaited to obtain the decoded payload bytes. Otherwise
    the response stream is read incrementally via ``aiter_bytes()`` and aborted
    as soon as the accumulated size exceeds ``max_bytes``.
    """
    if reader is not None:
        raw = await reader(response)
    else:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if getattr(response, "is_stream_consumed", False):
            raw = bytes(response.content)
            if len(raw) > max_bytes:
                raise error_cls(too_large_code)
        else:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise error_cls(too_large_code)
            raw = bytes(body)

    try:
        obj = json.loads(raw)
    except ValueError:
        if invalid_json_code is not None:
            raise error_cls(invalid_json_code) from None
        raise
    if not isinstance(obj, dict):
        raise error_cls(invalid_shape_code)
    return obj


async def bounded_json(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int = 1_048_576,
    allow_redirects: bool = False,
    error_cls: Callable[[str], Exception] = BoundedHttpError,
    redirect_code: str = "redirect_not_allowed",
    too_large_code: str = "upstream_body_too_large",
    invalid_shape_code: str = "upstream_invalid_shape",
    invalid_json_code: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Stream one JSON object response up to ``max_bytes``, rejecting redirects by default."""
    if not allow_redirects:
        kwargs["follow_redirects"] = False
    async with http.stream(method, url, **kwargs) as response:
        if not allow_redirects and 300 <= response.status_code < 400:
            raise error_cls(redirect_code)
        response.raise_for_status()
        return await read_bounded_json_response(
            response,
            max_bytes=max_bytes,
            error_cls=error_cls,
            too_large_code=too_large_code,
            invalid_shape_code=invalid_shape_code,
            invalid_json_code=invalid_json_code,
        )


__all__ = [
    "BoundedHttpError",
    "bounded_json",
    "read_bounded_json_response",
]
