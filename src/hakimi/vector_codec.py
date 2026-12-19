"""Zero-dependency vector codec, Fernet/Vault sealing wrappers, hybrid scoring, and backfill base.

Shared by all three memory tracks (DualMemory, OwnerMemoryStore, OwnerCloudMemory) and the
embedding client without importing any internal ``hakimi.*`` modules:
- E1 float16 semantic vector pack/unpack/cosine similarity (with optional numpy fast path)
- Legacy 192-dim blake2s hashed feature vector generator
- Context-bound Fernet/Vault vector sealing wrappers (100% wire-compatible with ``Vault``)
- Single canonical ``supports_kwarg`` reflection helper
- Safe optional embedder invocation (``embed_one_safe`` / ``embed_texts_safe``)
- Unified ``hybrid_score`` retrieval scoring and ``run_vector_backfill`` pipeline
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import logging
import math
import numbers
import operator
import re
import struct
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:
    _np = None

log = logging.getLogger("hakimi")

SEMANTIC_MAGIC = b"E1"
LEGACY_HASH_DIM = 192
LEGACY_HASH_BYTES = LEGACY_HASH_DIM * 4
_MAX_SEMANTIC_DIM = 0xFFFF

DEFAULT_EMBEDDING_MODEL = "gemini-embedding-2"
DEFAULT_EMBEDDING_DIM = 768
DEFAULT_VERTEX_EMBEDDING_LOCATION = "global"

DEFAULT_SEMANTIC_WEIGHT = 0.78
DEFAULT_SEMANTIC_LEX_WEIGHT = 0.22
DEFAULT_LEGACY_WEIGHT = 0.55
DEFAULT_LEGACY_LEX_WEIGHT = 0.45
DEFAULT_DECAY_SECONDS = 2_592_000.0

_LEGACY_WORD_RE = re.compile(r"[a-z0-9_]{2,}|[\u3400-\u9fff]")
_LEGACY_HAN_RE = re.compile(r"[\u3400-\u9fff]{2,}")
_UNSET = object()

__all__ = [
    "BackfillItem",
    "BackfillUpdate",
    "DEFAULT_DECAY_SECONDS",
    "DEFAULT_EMBEDDING_DIM",
    "DEFAULT_EMBEDDING_MODEL",
    "DEFAULT_LEGACY_LEX_WEIGHT",
    "DEFAULT_LEGACY_WEIGHT",
    "DEFAULT_SEMANTIC_LEX_WEIGHT",
    "DEFAULT_SEMANTIC_WEIGHT",
    "DEFAULT_VERTEX_EMBEDDING_LOCATION",
    "LEGACY_HASH_BYTES",
    "LEGACY_HASH_DIM",
    "SEMANTIC_MAGIC",
    "build_titled_doc_text",
    "cosine_similarity_blobs",
    "doc_doc_cos_threshold",
    "embed_one_safe",
    "embed_texts_safe",
    "format_embedding_wire_text",
    "hash_vector_192",
    "hybrid_score",
    "is_gemini_embedding_2",
    "is_global_only_embedding_model",
    "is_semantic_blob",
    "lexical_overlap_norm",
    "make_fernet",
    "open_context_payload",
    "open_vector_blob",
    "pack_semantic_vector",
    "resolve_vector_similarity",
    "run_vector_backfill",
    "seal_context_payload",
    "seal_vector_blob",
    "supports_kwarg",
    "tokenize_legacy_terms",
    "try_open_vector_blob",
    "unpack_semantic_vector",
]


# ---------------------------------------------------------------------------
# Gemini Embedding 2 model detection, thresholds, and inline wire prefixes
# ---------------------------------------------------------------------------


def is_gemini_embedding_2(model: str) -> bool:
    """Return True for any Gemini Embedding 2 model name (GA or preview)."""
    return str(model or "").strip().lower().split("/")[-1].startswith("gemini-embedding-2")


def is_global_only_embedding_model(model: str) -> bool:
    """Return True for GA Gemini Embedding 2 models served on Vertex ``global``."""
    norm = str(model or "").strip().lower().split("/")[-1]
    return norm.startswith("gemini-embedding-2") and not norm.endswith("-preview")


def doc_doc_cos_threshold(base_001: float, model: str, *, delta: float = -0.03) -> float:
    """Adjust a doc-doc cosine threshold calibrated on 001 for gemini-embedding-2."""
    return round(base_001 + delta, 4) if is_gemini_embedding_2(model) else base_001


def build_titled_doc_text(
    model: str,
    title: str | None,
    body: str,
    *,
    max_chars: int = 12000,
) -> str:
    """Format a document with title/body using Gemini Embedding 2 inline syntax when enabled."""
    body_clean = str(body or "").strip()
    title_raw = " ".join(str(title or "").replace("|", " ").split()).strip()
    if not title_raw and not body_clean:
        return ""
    if is_gemini_embedding_2(model):
        ct = title_raw or "none"
        cb = body_clean or ct
        return f"title: {ct} | text: {cb}"[:max_chars]
    return " ".join(p for p in (title_raw, body_clean) if p)[:max_chars]


def format_embedding_wire_text(
    text: str,
    *,
    model: str,
    task_type: str,
    title: str | None = None,
    query_task: str = "question answering",
) -> str:
    """Format wire text with Gemini Embedding 2 inline task/title prefixes (idempotent)."""
    raw = str(text or "").strip()
    if not raw or not is_gemini_embedding_2(model):
        return raw
    tt = str(task_type or "").strip().upper()
    if tt == "RETRIEVAL_QUERY":
        if raw.startswith("task: ") and " | query: " in raw[:96]:
            return raw
        qt = (query_task or "question answering").strip() or "question answering"
        return f"task: {qt} | query: {raw}"
    if tt == "SEMANTIC_SIMILARITY":
        if raw.startswith("task: ") and " | query: " in raw[:96]:
            return raw
        return f"task: sentence similarity | query: {raw}"
    if raw.startswith("title: ") and " | text: " in raw[:240]:
        return raw
    ct = " ".join(str(title or "").replace("|", " ").split()).strip() or "none"
    return f"title: {ct} | text: {raw}"


# ---------------------------------------------------------------------------
# E1 float16 semantic vector codec & cosine similarity
# ---------------------------------------------------------------------------


def pack_semantic_vector(values: Sequence[float]) -> bytes:
    """L2-normalize a non-zero vector and pack as ``b'E1' + <H dim + <{dim}e``."""
    if isinstance(values, str | bytes | bytearray | memoryview) or not isinstance(values, Sequence):
        raise ValueError("embedding vector must be a numeric sequence")
    dim = len(values)
    if dim <= 0:
        raise ValueError("embedding vector must be non-empty")
    if dim > _MAX_SEMANTIC_DIM:
        raise ValueError("embedding dimension exceeds uint16 limit")

    vec: list[float] = []
    max_abs = 0.0
    for item in values:
        if isinstance(item, bool) or not isinstance(item, numbers.Real):
            raise ValueError("embedding vector must contain finite real numbers")
        num = float(item)
        if not math.isfinite(num):
            raise ValueError("embedding vector contains NaN or Inf")
        abs_num = abs(num)
        if abs_num > max_abs:
            max_abs = abs_num
        vec.append(num)

    if max_abs == 0.0:
        normed = [0.0] * dim
    else:
        scaled = [x / max_abs for x in vec]
        norm = math.sqrt(math.fsum(x * x for x in scaled))
        if not math.isfinite(norm) or norm == 0.0:
            normed = [0.0] * dim
        else:
            normed = [x / norm for x in scaled]

    return SEMANTIC_MAGIC + struct.pack("<H", dim) + struct.pack(f"<{dim}e", *normed)


def is_semantic_blob(blob: bytes | bytearray | memoryview | None) -> bool:
    """Return True iff ``blob`` has a valid ``E1`` semantic vector header and byte length."""
    if not isinstance(blob, bytes | bytearray | memoryview):
        return False
    mv = memoryview(blob)
    if len(mv) < 6 or mv[:2].tobytes() != SEMANTIC_MAGIC:
        return False
    (dim,) = struct.unpack_from("<H", mv, 2)
    return dim > 0 and len(mv) == 4 + dim * 2


def unpack_semantic_vector(
    blob: bytes | bytearray | memoryview | None,
) -> tuple[str, tuple[float, ...]] | None:
    """Decode an ``E1`` semantic vector or legacy 192-dim float32 hashed vector."""
    if not isinstance(blob, bytes | bytearray | memoryview):
        return None
    mv = memoryview(blob)
    if len(mv) >= 6 and mv[:2].tobytes() == SEMANTIC_MAGIC:
        (dim,) = struct.unpack_from("<H", mv, 2)
        if dim > 0 and len(mv) == 4 + dim * 2:
            values = struct.unpack_from(f"<{dim}e", mv, 4)
            if all(math.isfinite(v) for v in values):
                return ("semantic", values)
            return None
    if len(mv) == LEGACY_HASH_BYTES:
        values = struct.unpack_from(f"<{LEGACY_HASH_DIM}f", mv, 0)
        if all(math.isfinite(v) for v in values):
            return ("legacy_hash", values)
        return None
    return None


def cosine_similarity_blobs(
    a: bytes | bytearray | memoryview | None,
    b: bytes | bytearray | memoryview | None,
    *,
    np_module: Any = _UNSET,
) -> float | None:
    """Compute dot-product cosine similarity for two compatible packed vector blobs."""
    if not isinstance(a, bytes | bytearray | memoryview) or not isinstance(
        b, bytes | bytearray | memoryview
    ):
        return None

    np_mod = _np if np_module is _UNSET else np_module
    if np_mod is not None:
        a_sem = is_semantic_blob(a)
        b_sem = is_semantic_blob(b)
        if a_sem and b_sem:
            (dim_a,) = struct.unpack_from("<H", a, 2)
            (dim_b,) = struct.unpack_from("<H", b, 2)
            if dim_a != dim_b:
                return None
            va = np_mod.frombuffer(a, dtype="<f2", offset=4).astype(np_mod.float32)
            vb = np_mod.frombuffer(b, dtype="<f2", offset=4).astype(np_mod.float32)
            if not (
                bool(np_mod.all(np_mod.isfinite(va))) and bool(np_mod.all(np_mod.isfinite(vb)))
            ):
                return None
            dot = float(np_mod.dot(va, vb))
            return max(-1.0, min(1.0, dot)) if math.isfinite(dot) else None
        if not a_sem and not b_sem and len(a) == LEGACY_HASH_BYTES and len(b) == LEGACY_HASH_BYTES:
            va = np_mod.frombuffer(a, dtype="<f4")
            vb = np_mod.frombuffer(b, dtype="<f4")
            if not (
                bool(np_mod.all(np_mod.isfinite(va))) and bool(np_mod.all(np_mod.isfinite(vb)))
            ):
                return None
            dot = float(np_mod.dot(va, vb))
            return max(-1.0, min(1.0, dot)) if math.isfinite(dot) else None
        return None

    unpacked_a = unpack_semantic_vector(a)
    unpacked_b = unpack_semantic_vector(b)
    if unpacked_a is None or unpacked_b is None:
        return None
    kind_a, vec_a = unpacked_a
    kind_b, vec_b = unpacked_b
    if kind_a != kind_b or len(vec_a) != len(vec_b):
        return None
    dot = sum(map(operator.mul, vec_a, vec_b))
    if not math.isfinite(dot):
        return None
    return max(-1.0, min(1.0, float(dot)))


# ---------------------------------------------------------------------------
# Legacy 192-dim blake2s feature hash vector generator
# ---------------------------------------------------------------------------


def tokenize_legacy_terms(text: str) -> set[str]:
    """Extract lowercase ASCII tokens (len >= 2), CJK unigrams, and CJK bigrams."""
    raw = str(text or "")
    words = _LEGACY_WORD_RE.findall(raw.lower())
    han = _LEGACY_HAN_RE.findall(raw)
    return set(words + [s[i : i + 2] for s in han for i in range(len(s) - 1)])


def hash_vector_192(text: str, *, tokens: Iterable[str] | None = None) -> bytes:
    """Compute a normalized 192-dim little-endian float32 blake2s feature hash vector."""
    values = [0.0] * LEGACY_HASH_DIM
    if tokens is None:
        words: Iterable[str] = tokenize_legacy_terms(text)
    elif isinstance(tokens, set | frozenset):
        words = tokens
    else:
        words = set(tokens)
    for word in words:
        digest = hashlib.blake2s(word.encode("utf-8"), digest_size=4).digest()
        values[int.from_bytes(digest[:2], "little") % LEGACY_HASH_DIM] += 1 if digest[2] & 1 else -1
    norm = math.sqrt(sum(x * x for x in values)) or 1.0
    return struct.pack(f"<{LEGACY_HASH_DIM}f", *(x / norm for x in values))


# ---------------------------------------------------------------------------
# Context-bound Fernet / Vault vector sealing wrappers
# ---------------------------------------------------------------------------


def make_fernet(key: str | bytes) -> Any:
    """Create a ``cryptography.fernet.Fernet`` cipher from a base64 key string or bytes."""
    from cryptography.fernet import Fernet

    raw_key = key.encode("ascii") if isinstance(key, str) else bytes(key)
    return Fernet(raw_key)


def seal_context_payload(vault_or_cipher: Any, context: str, data: Any) -> bytes:
    """Seal JSON-serializable data bound to ``context`` via a Vault or raw Fernet cipher.

    Produces the exact same wire format as ``security.Vault.seal``:
    ``Fernet.encrypt(json.dumps({"context": context, "data": data}, ensure_ascii=False).encode())``.
    """
    seal_fn = getattr(vault_or_cipher, "seal", None)
    if callable(seal_fn):
        return seal_fn(context, data)
    encrypt_fn = getattr(vault_or_cipher, "encrypt", None)
    if callable(encrypt_fn):
        raw = json.dumps({"context": context, "data": data}, ensure_ascii=False).encode("utf-8")
        return encrypt_fn(raw)
    raise TypeError("vault_or_cipher must provide seal() or encrypt()")


def open_context_payload(vault_or_cipher: Any, context: str, token: bytes) -> Any:
    """Decrypt a context-bound payload sealed by ``Vault.seal`` or ``seal_context_payload``."""
    open_fn = getattr(vault_or_cipher, "open", None)
    if callable(open_fn):
        return open_fn(context, token)
    decrypt_fn = getattr(vault_or_cipher, "decrypt", None)
    if callable(decrypt_fn):
        obj = json.loads(decrypt_fn(token))
        if (
            not isinstance(obj, dict)
            or not isinstance(obj.get("context"), str)
            or not hmac.compare_digest(obj["context"], context)
        ):
            raise ValueError("ciphertext_context_mismatch")
        return obj["data"]
    raise TypeError("vault_or_cipher must provide open() or decrypt()")


def seal_vector_blob(
    vault_or_cipher: Any,
    context: str,
    raw_vec: bytes | bytearray | memoryview,
) -> bytes:
    """Seal a packed vector blob (E1 semantic or 192-d legacy hash) into a Fernet/Vault token."""
    encoded = base64.b64encode(bytes(raw_vec)).decode("ascii")
    return seal_context_payload(vault_or_cipher, context, encoded)


def open_vector_blob(vault_or_cipher: Any, context: str, token: bytes) -> bytes:
    """Decrypt and base64-decode a sealed vector blob, preserving Vault context checks."""
    encoded = open_context_payload(vault_or_cipher, context, token)
    if not isinstance(encoded, str | bytes | bytearray):
        raise ValueError("sealed_vector_payload_invalid")
    return base64.b64decode(encoded)


def try_open_vector_blob(vault_or_cipher: Any, context: str, token: bytes) -> bytes | None:
    """Decrypt and decode a sealed vector blob, returning None on any decrypt/decode error."""
    try:
        return open_vector_blob(vault_or_cipher, context, token)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Canonical kwarg reflection & safe optional embedder wrappers
# ---------------------------------------------------------------------------


def supports_kwarg(fn: Any, name: str) -> bool:
    """Return True if callable ``fn`` accepts keyword argument ``name`` (or ``**kwargs``)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD
        or (
            p.name == name
            and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        )
        for p in sig.parameters.values()
    )


async def embed_one_safe(
    embedder: Any,
    text: str,
    *,
    task_type: str = "RETRIEVAL_DOCUMENT",
    budget_lane: str = "memory",
    subject: str = "embeddings",
    purpose: str = "memory_embed",
) -> bytes | None:
    """Invoke an optional EmbeddingClient safely, returning a valid semantic blob or None."""
    if embedder is None or not str(text or "").strip():
        return None
    fn = getattr(embedder, "embed_one", None)
    if callable(fn):
        kwargs: dict[str, Any] = {}
        for k, v in (
            ("task_type", task_type),
            ("budget_lane", budget_lane),
            ("subject", subject),
            ("purpose", purpose),
        ):
            if supports_kwarg(fn, k):
                kwargs[k] = v
        try:
            res = fn(text, **kwargs)
            blob = await res if inspect.isawaitable(res) else res
        except Exception as exc:
            log.debug("event=embed_one_failed purpose=%s exc=%s", purpose, type(exc).__name__)
            return None
        return bytes(blob) if is_semantic_blob(blob) else None
    batch = await embed_texts_safe(
        embedder,
        [text],
        task_type=task_type,
        budget_lane=budget_lane,
        subject=subject,
        purpose=purpose,
    )
    return batch[0] if batch else None


async def embed_texts_safe(
    embedder: Any,
    texts: Sequence[str],
    *,
    task_type: str = "RETRIEVAL_DOCUMENT",
    budget_lane: str = "memory",
    subject: str = "embeddings",
    purpose: str = "memory_embed",
) -> list[bytes | None]:
    """Batch-embed texts via an optional EmbeddingClient, returning None entries on fallback."""
    items = list(texts)
    if not items or embedder is None:
        return [None] * len(items)
    fn = getattr(embedder, "embed_texts", None)
    if callable(fn):
        kwargs: dict[str, Any] = {}
        for k, v in (
            ("task_type", task_type),
            ("budget_lane", budget_lane),
            ("subject", subject),
            ("purpose", purpose),
        ):
            if supports_kwarg(fn, k):
                kwargs[k] = v
        try:
            res = fn(items, **kwargs)
            blobs = await res if inspect.isawaitable(res) else res
        except Exception as exc:
            log.debug("event=embed_texts_failed purpose=%s exc=%s", purpose, type(exc).__name__)
            return [None] * len(items)
        if not isinstance(blobs, Sequence) or isinstance(blobs, str | bytes):
            return [None] * len(items)
        out: list[bytes | None] = []
        for idx in range(len(items)):
            raw = blobs[idx] if idx < len(blobs) else None
            out.append(bytes(raw) if is_semantic_blob(raw) else None)
        return out
    out_single: list[bytes | None] = []
    for item in items:
        out_single.append(
            await embed_one_safe(
                embedder,
                item,
                task_type=task_type,
                budget_lane=budget_lane,
                subject=subject,
                purpose=purpose,
            )
        )
    return out_single


# ---------------------------------------------------------------------------
# Unified hybrid retrieval scoring & bounded vector backfill pipeline
# ---------------------------------------------------------------------------


def lexical_overlap_norm(overlap: int, query_term_count: int, *, cap: int = 6) -> float:
    """Normalize lexical term overlap count into [0.0, 1.0]."""
    if query_term_count <= 0 or overlap <= 0:
        return 0.0
    return min(1.0, overlap / max(1, min(query_term_count, cap)))


def resolve_vector_similarity(
    entry_vec: bytes | bytearray | memoryview | None,
    *,
    semantic_query_vec: bytes | bytearray | memoryview | None = None,
    legacy_query_vec: bytes | bytearray | memoryview | None = None,
) -> tuple[float, bool]:
    """Compute non-negative cosine similarity for an entry vector and indicate semantic mode."""
    if entry_vec is None:
        return (0.0, False)
    if is_semantic_blob(entry_vec):
        if semantic_query_vec is None:
            return (0.0, False)
        sim = cosine_similarity_blobs(semantic_query_vec, entry_vec)
        if sim is None:
            return (0.0, False)
        return (max(0.0, sim), True)
    if legacy_query_vec is None:
        return (0.0, False)
    sim = cosine_similarity_blobs(legacy_query_vec, entry_vec)
    if sim is None:
        return (0.0, False)
    return (max(0.0, sim), False)


def hybrid_score(
    vec_sim: float,
    lex_norm: float,
    *,
    used_semantic: bool = True,
    lexical_only: bool = False,
    semantic_weight: float = DEFAULT_SEMANTIC_WEIGHT,
    legacy_weight: float = DEFAULT_LEGACY_WEIGHT,
    lex_weight: float | None = None,
    age_seconds: float = 0.0,
    recency_weight: float = 0.0,
    decay_seconds: float = DEFAULT_DECAY_SECONDS,
    heat: int = 0,
    heat_step: float = 0.0,
    heat_cap: int = 10,
) -> float:
    """Compute unified [0.0, 1.0] hybrid retrieval score across all three memory tracks."""
    sim = max(0.0, float(vec_sim)) if math.isfinite(vec_sim) else 0.0
    lex = max(0.0, min(1.0, float(lex_norm))) if math.isfinite(lex_norm) else 0.0

    if lexical_only:
        base = lex
    elif used_semantic:
        w_lex = (
            float(lex_weight)
            if lex_weight is not None
            else (
                DEFAULT_SEMANTIC_LEX_WEIGHT
                if semantic_weight == DEFAULT_SEMANTIC_WEIGHT
                else (1.0 - semantic_weight)
            )
        )
        base = max(sim, semantic_weight * sim + w_lex * lex)
    else:
        w_lex = (
            float(lex_weight)
            if lex_weight is not None
            else (
                DEFAULT_LEGACY_LEX_WEIGHT
                if legacy_weight == DEFAULT_LEGACY_WEIGHT
                else (1.0 - legacy_weight)
            )
        )
        base = max(sim, legacy_weight * sim + w_lex * lex)

    if base <= 0.0:
        return 0.0

    recency_bonus = 0.0
    if recency_weight > 0.0 and decay_seconds > 0.0:
        age = max(0.0, float(age_seconds)) if math.isfinite(age_seconds) else 0.0
        recency_bonus = recency_weight * math.exp(-age / decay_seconds)

    heat_bonus = 0.0
    if heat_step > 0.0 and heat > 0 and heat_cap > 0:
        heat_bonus = min(int(heat), int(heat_cap)) * heat_step

    return min(1.0, max(0.0, base + recency_bonus + heat_bonus))


@dataclass(frozen=True, slots=True)
class BackfillItem:
    """One candidate record queued for legacy -> E1 semantic vector backfill."""

    item_id: str
    text: str
    meta: Any = None


@dataclass(frozen=True, slots=True)
class BackfillUpdate:
    """One validated E1 semantic vector ready to be sealed and persisted."""

    item_id: str
    vector: bytes
    meta: Any = None


async def run_vector_backfill(
    embedder: Any,
    candidates: (
        Sequence[BackfillItem]
        | Callable[[], Awaitable[Sequence[BackfillItem]] | Sequence[BackfillItem]]
    ),
    apply_updates: Callable[[list[BackfillUpdate]], Awaitable[int] | int],
    *,
    limit: int = 20,
    task_type: str = "RETRIEVAL_DOCUMENT",
    budget_lane: str = "memory",
    subject: str = "embeddings",
    purpose: str = "memory_backfill",
) -> int:
    """Execute a bounded select -> batch-embed -> validate -> persist backfill pass."""
    if embedder is None or limit <= 0:
        return 0
    raw_candidates = candidates() if callable(candidates) else candidates
    if inspect.isawaitable(raw_candidates):
        raw_candidates = await raw_candidates
    items = list(raw_candidates)[: int(limit)]
    if not items:
        return 0
    blobs = await embed_texts_safe(
        embedder,
        [item.text for item in items],
        task_type=task_type,
        budget_lane=budget_lane,
        subject=subject,
        purpose=purpose,
    )
    updates = [
        BackfillUpdate(item_id=item.item_id, vector=bytes(blob), meta=item.meta)
        for item, blob in zip(items, blobs, strict=True)
        if is_semantic_blob(blob)
    ]
    if not updates:
        return 0
    res = apply_updates(updates)
    if inspect.isawaitable(res):
        res = await res
    return int(res)
