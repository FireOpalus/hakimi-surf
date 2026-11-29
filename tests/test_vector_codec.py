"""Dedicated unit tests for zero-dependency vector_codec, hybrid_score, and backfill helpers."""

from __future__ import annotations

import ast
import base64
import functools
import math
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet, InvalidToken

import hakimi.vector_codec as vc
from hakimi.dual_memory import similarity as dual_similarity
from hakimi.dual_memory import terms as dual_terms
from hakimi.dual_memory import vector as dual_vector
from hakimi.memory_hub import MemoryHub
from hakimi.owner_memory import (
    _legacy_terms,
    _legacy_vector,
)
from hakimi.security import Rejected, Vault
from hakimi.vector_codec import (
    DEFAULT_DECAY_SECONDS,
    LEGACY_HASH_BYTES,
    LEGACY_HASH_DIM,
    SEMANTIC_MAGIC,
    BackfillItem,
    BackfillUpdate,
    cosine_similarity_blobs,
    embed_one_safe,
    embed_texts_safe,
    hash_vector_192,
    hybrid_score,
    is_semantic_blob,
    lexical_overlap_norm,
    make_fernet,
    open_context_payload,
    open_vector_blob,
    pack_semantic_vector,
    resolve_vector_similarity,
    run_vector_backfill,
    seal_context_payload,
    seal_vector_blob,
    supports_kwarg,
    tokenize_legacy_terms,
    try_open_vector_blob,
    unpack_semantic_vector,
)

# ---------------------------------------------------------------------------
# 1. Zero-dependency architectural guarantee
# ---------------------------------------------------------------------------


def test_vector_codec_has_zero_internal_hakimi_imports():
    """vector_codec.py must stay a zero-internal-dependency leaf module."""
    codec_path = Path(vc.__file__)
    tree = ast.parse(codec_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("hakimi"), f"Unexpected import {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Unexpected relative import from {node.module}"
            if node.module:
                assert not node.module.startswith("hakimi"), f"Unexpected import {node.module}"


# ---------------------------------------------------------------------------
# 2. E1 float16 encode/decode & cosine similarity backward compatibility
# ---------------------------------------------------------------------------


def test_e1_float16_roundtrip_and_wire_format_compatibility():
    # Exact wire format: b"E1" + uint16 little-endian dim + float16 little-endian L2-normed values.
    blob = pack_semantic_vector([3.0, 4.0])
    assert blob[:2] == SEMANTIC_MAGIC == b"E1"
    assert struct.unpack_from("<H", blob, 2) == (2,)
    assert len(blob) == 4 + 2 * 2
    assert is_semantic_blob(blob) is True
    assert is_semantic_blob(bytearray(blob)) is True
    assert is_semantic_blob(memoryview(blob)) is True

    decoded = unpack_semantic_vector(blob)
    assert decoded is not None
    kind, vals = decoded
    assert kind == "semantic"
    assert vals[0] == pytest.approx(0.6, abs=1e-3)
    assert vals[1] == pytest.approx(0.8, abs=1e-3)

    # Pre-existing E1 bytes generated before refactor decode cleanly.
    raw_existing = b"E1" + struct.pack("<H", 3) + struct.pack("<3e", 1.0, 0.0, 0.0)
    assert is_semantic_blob(raw_existing) is True
    assert unpack_semantic_vector(raw_existing) == ("semantic", (1.0, 0.0, 0.0))

    # dim=382 produces 768 bytes == LEGACY_HASH_BYTES and must still classify as semantic.
    sem_382 = pack_semantic_vector([1.0] + [0.0] * 381)
    assert len(sem_382) == LEGACY_HASH_BYTES
    assert is_semantic_blob(sem_382) is True
    assert unpack_semantic_vector(sem_382)[0] == "semantic"


def test_e1_float16_edge_cases_and_invalid_inputs():
    # Zero vector normalizes cleanly without division by zero.
    zero = pack_semantic_vector([0.0, 0.0, 0.0])
    assert unpack_semantic_vector(zero) == ("semantic", (0.0, 0.0, 0.0))

    # Huge magnitudes normalize cleanly without float overflow.
    huge = pack_semantic_vector([1e250, 1e250])
    _, huge_vals = unpack_semantic_vector(huge)
    assert huge_vals[0] == pytest.approx(math.sqrt(0.5), abs=1e-3)
    assert huge_vals[1] == pytest.approx(math.sqrt(0.5), abs=1e-3)

    for bad in (
        [],
        [True, 1.0],
        [float("nan"), 1.0],
        [float("inf"), 0.0],
        [float("-inf"), 0.0],
        ["1.0"],
        "abc",
        b"bytes",
    ):
        with pytest.raises(ValueError):
            pack_semantic_vector(bad)  # type: ignore[arg-type]

    # Corrupt, truncated, NaN, and non-bytes inputs safely return False / None.
    nan_e1 = b"E1" + struct.pack("<H", 2) + struct.pack("<2e", float("nan"), 1.0)
    nan_legacy = struct.pack("<192f", *([float("nan")] + [0.0] * 191))
    assert is_semantic_blob(None) is False
    assert is_semantic_blob(b"E1\x00\x00") is False
    assert is_semantic_blob(b"E1\x02\x00\x00") is False
    assert unpack_semantic_vector(None) is None
    assert unpack_semantic_vector(b"short") is None
    assert unpack_semantic_vector(nan_e1) is None
    assert unpack_semantic_vector(nan_legacy) is None
    assert cosine_similarity_blobs(nan_e1, zero) is None
    assert cosine_similarity_blobs(None, zero) is None


def test_cosine_similarity_pure_python_and_numpy_parity():
    v1 = pack_semantic_vector([1.0, 2.0, 3.0, 4.0])
    v2 = pack_semantic_vector([4.0, 3.0, 2.0, 1.0])
    leg1 = hash_vector_192("今天去看流星雨")
    leg2 = hash_vector_192("流星雨天文观测")

    class _FakeArray:
        def __init__(self, vals):
            self.vals = [float(v) for v in vals]

        def astype(self, _dtype):
            return self

    class _FakeNumpy:
        float32 = "float32"

        @staticmethod
        def frombuffer(buf, dtype, offset=0):
            fmt = "<{}e" if dtype == "<f2" else "<{}f"
            item_size = 2 if dtype == "<f2" else 4
            count = (len(buf) - offset) // item_size
            return _FakeArray(struct.unpack_from(fmt.format(count), buf, offset))

        @staticmethod
        def isfinite(arr):
            return [math.isfinite(x) for x in arr.vals]

        @staticmethod
        def all(flags):
            return all(flags)

        @staticmethod
        def dot(a, b):
            return sum(x * y for x, y in zip(a.vals, b.vals, strict=True))

    pure_sem = cosine_similarity_blobs(v1, v2, np_module=None)
    np_sem = cosine_similarity_blobs(v1, v2, np_module=_FakeNumpy)
    assert pure_sem is not None and np_sem is not None
    assert pure_sem == pytest.approx(np_sem, abs=1e-6)

    pure_leg = cosine_similarity_blobs(leg1, leg2, np_module=None)
    np_leg = cosine_similarity_blobs(leg1, leg2, np_module=_FakeNumpy)
    assert pure_leg is not None and np_leg is not None
    assert pure_leg == pytest.approx(np_leg, abs=1e-6)

    # Cross-kind and mismatched-dim return None on both paths.
    assert cosine_similarity_blobs(v1, leg1, np_module=None) is None
    assert cosine_similarity_blobs(v1, leg1, np_module=_FakeNumpy) is None
    assert (
        cosine_similarity_blobs(v1, pack_semantic_vector([1.0, 0.0]), np_module=_FakeNumpy) is None
    )


# ---------------------------------------------------------------------------
# 3. 192-d hash vector determinism & cross-track parity
# ---------------------------------------------------------------------------


def test_hash_vector_192_determinism_and_legacy_parity():
    sample = "Rust 异步网络服务 与 橘色小猫 2026_test"
    terms = tokenize_legacy_terms(sample)
    assert "rust" in terms
    assert "2026_test" in terms
    assert "橘色" in terms and "小猫" in terms
    assert terms == dual_terms(sample) == _legacy_terms(sample)

    vec_a = hash_vector_192(sample)
    vec_b = hash_vector_192(sample)
    assert vec_a == vec_b
    assert len(vec_a) == LEGACY_HASH_BYTES == LEGACY_HASH_DIM * 4
    assert vec_a == dual_vector(sample) == _legacy_vector(sample)
    assert is_semantic_blob(vec_a) is False

    decoded = unpack_semantic_vector(vec_a)
    assert decoded is not None
    assert decoded[0] == "legacy_hash"
    assert len(decoded[1]) == LEGACY_HASH_DIM
    assert math.sqrt(sum(v * v for v in decoded[1])) == pytest.approx(1.0, abs=1e-5)

    # Empty string packs cleanly to all-zero 768-byte legacy vector.
    empty_vec = hash_vector_192("")
    assert len(empty_vec) == LEGACY_HASH_BYTES
    assert unpack_semantic_vector(empty_vec) == ("legacy_hash", (0.0,) * LEGACY_HASH_DIM)

    # Custom pre-tokenized iterable matches default behavior.
    assert hash_vector_192(sample, tokens=list(terms)) == vec_a
    assert dual_similarity(vec_a, vec_b) == pytest.approx(1.0, abs=1e-5)


# ---------------------------------------------------------------------------
# 4. Fernet / Vault wire-format backward compatibility
# ---------------------------------------------------------------------------


def test_fernet_and_vault_vector_sealing_wire_compatibility():
    key_str = Fernet.generate_key().decode("ascii")
    vault = Vault(key_str)
    fernet = make_fernet(key_str)
    fernet_from_bytes = make_fernet(key_str.encode("ascii"))

    sem_vec = pack_semantic_vector([0.25, -0.5, 0.75, 1.0])
    leg_vec = hash_vector_192("火锅与星空")
    ctx = "owner-memory:v:om_12345"

    # 1. Existing Vault.seal(ctx, b64) row opens identically via Vault and raw Fernet.
    legacy_vault_row = vault.seal(ctx, base64.b64encode(sem_vec).decode("ascii"))
    assert open_vector_blob(vault, ctx, legacy_vault_row) == sem_vec
    assert open_vector_blob(fernet, ctx, legacy_vault_row) == sem_vec
    assert open_vector_blob(fernet_from_bytes, ctx, legacy_vault_row) == sem_vec

    # 2. New seal_vector_blob(fernet, ...) opens cleanly via existing Vault.open!
    fernet_sealed = seal_vector_blob(fernet, ctx, leg_vec)
    assert base64.b64decode(vault.open(ctx, fernet_sealed)) == leg_vec
    assert open_vector_blob(vault, ctx, fernet_sealed) == leg_vec

    # 3. Raw vector bytes and base64 never appear in ciphertext.
    vault_sealed = seal_vector_blob(vault, ctx, sem_vec)
    assert sem_vec not in vault_sealed
    assert base64.b64encode(sem_vec) not in vault_sealed

    # 4. Context binding prevents cross-row ciphertext swapping.
    with pytest.raises(Rejected, match="ciphertext_context_mismatch"):
        open_vector_blob(vault, "owner-memory:v:other", vault_sealed)
    with pytest.raises(ValueError, match="ciphertext_context_mismatch"):
        open_vector_blob(fernet, "owner-memory:v:other", vault_sealed)
    assert try_open_vector_blob(vault, "owner-memory:v:other", vault_sealed) is None
    assert try_open_vector_blob(fernet, ctx, b"not-a-valid-token") is None

    # 5. Wrong key fails cleanly.
    other_fernet = make_fernet(Fernet.generate_key())
    with pytest.raises(InvalidToken):
        open_vector_blob(other_fernet, ctx, vault_sealed)
    assert try_open_vector_blob(other_fernet, ctx, vault_sealed) is None

    # 6. Generic JSON context payload helper matches Vault.seal / Vault.open.
    payload = {"topic": "测试", "tags": ["a", "b"]}
    tok = seal_context_payload(fernet, "ctx:json", payload)
    assert vault.open("ctx:json", tok) == payload
    assert open_context_payload(fernet, "ctx:json", vault.seal("ctx:json", payload)) == payload

    with pytest.raises(TypeError):
        seal_context_payload(object(), "ctx", "x")
    with pytest.raises(TypeError):
        open_context_payload(object(), "ctx", tok)


# ---------------------------------------------------------------------------
# 5. Canonical supports_kwarg reflection utility
# ---------------------------------------------------------------------------


def test_supports_kwarg_covers_all_callable_shapes():
    def plain(a, b=1):
        return a + b

    def kw_only(a, *, query_vector=None):
        return (a, query_vector)

    def pos_only(query_vector, /):
        return query_vector

    def var_kw(a, **kwargs):
        return (a, kwargs)

    class _Obj:
        def method(self, text, *, recall=False):
            return (text, recall)

    assert supports_kwarg(plain, "b") is True
    assert supports_kwarg(plain, "missing") is False
    assert supports_kwarg(kw_only, "query_vector") is True
    assert supports_kwarg(pos_only, "query_vector") is False
    assert supports_kwarg(var_kw, "anything_at_all") is True
    assert supports_kwarg(_Obj().method, "recall") is True
    assert supports_kwarg(_Obj().method, "query_vector") is False
    assert supports_kwarg(functools.partial(kw_only, 1), "query_vector") is True
    assert supports_kwarg(None, "x") is False
    assert supports_kwarg(123, "x") is False


# ---------------------------------------------------------------------------
# 6. Unified hybrid_score, lexical_overlap_norm, resolve_vector_similarity
# ---------------------------------------------------------------------------


def test_hybrid_score_matches_all_three_memory_tracks_exactly():
    # Lexical overlap normalization
    assert lexical_overlap_norm(0, 4) == 0.0
    assert lexical_overlap_norm(2, 0) == 0.0
    assert lexical_overlap_norm(3, 6) == pytest.approx(0.5)
    assert lexical_overlap_norm(8, 10, cap=6) == 1.0

    # Track 1: OwnerMemoryStore semantic + recency + heat
    age = 86_400.0
    vec_sim = 0.60
    lex = 0.80
    expected_owner = min(
        1.0,
        max(vec_sim, 0.78 * vec_sim + 0.22 * lex)
        + 0.06 * math.exp(-age / DEFAULT_DECAY_SECONDS)
        + min(12, 10) * 0.005,
    )
    assert (
        hybrid_score(
            vec_sim,
            lex,
            used_semantic=True,
            age_seconds=age,
            recency_weight=0.06,
            heat=12,
            heat_step=0.005,
        )
        == expected_owner
    )

    # Track 2: DualMemory legacy hash + recency + heat
    expected_dual = min(
        1.0,
        max(0.40, 0.55 * 0.40 + 0.45 * 0.50)
        + 0.05 * math.exp(-age / DEFAULT_DECAY_SECONDS)
        + min(5, 10) * 0.004,
    )
    assert (
        hybrid_score(
            0.40,
            0.50,
            used_semantic=False,
            age_seconds=age,
            recency_weight=0.05,
            heat=5,
            heat_step=0.004,
        )
        == expected_dual
    )

    # Track 3: OwnerCloudMemory lexical-only and semantic-only
    assert hybrid_score(0.0, 0.70, lexical_only=True) == pytest.approx(0.70)
    assert hybrid_score(0.85, 0.10, used_semantic=True) == pytest.approx(0.85)

    # Zero relevance stays 0.0 even with recency and heat bonuses
    assert (
        hybrid_score(
            0.0,
            0.0,
            used_semantic=True,
            age_seconds=0.0,
            recency_weight=0.06,
            heat=10,
            heat_step=0.005,
        )
        == 0.0
    )

    # Non-finite values clamp safely without NaN leakage
    assert hybrid_score(float("nan"), float("inf"), used_semantic=True) == 0.0

    # resolve_vector_similarity handles semantic, legacy, mismatched, and missing inputs
    sem_a = pack_semantic_vector([1.0, 0.0])
    sem_b = pack_semantic_vector([0.6, 0.8])
    leg = hash_vector_192("天文")
    sim_s, is_s = resolve_vector_similarity(sem_b, semantic_query_vec=sem_a, legacy_query_vec=leg)
    assert is_s is True and sim_s == pytest.approx(0.6, abs=1e-3)
    sim_l, is_l = resolve_vector_similarity(leg, semantic_query_vec=sem_a, legacy_query_vec=leg)
    assert is_l is False and sim_l == pytest.approx(1.0, abs=1e-5)
    assert resolve_vector_similarity(None, semantic_query_vec=sem_a) == (0.0, False)
    assert resolve_vector_similarity(sem_a, semantic_query_vec=None, legacy_query_vec=leg) == (
        0.0,
        False,
    )


# ---------------------------------------------------------------------------
# 7. Shared run_vector_backfill & embed_*_safe helpers
# ---------------------------------------------------------------------------


async def test_run_vector_backfill_handles_filtering_limits_and_async_callbacks():
    valid_a = pack_semantic_vector([1.0, 0.0])
    valid_c = pack_semantic_vector([0.0, 1.0])

    class _PartialEmbedder:
        def __init__(self) -> None:
            self.seen: list[list[str]] = []

        async def embed_texts(self, texts, *, task_type="RETRIEVAL_DOCUMENT", purpose=""):
            self.seen.append(list(texts))
            # Return valid, invalid/None, valid
            return [valid_a, b"corrupt", valid_c][: len(texts)]

    emb = _PartialEmbedder()
    applied: list[BackfillUpdate] = []

    async def _select():
        return [
            BackfillItem("id1", "alpha", meta=100.0),
            BackfillItem("id2", "beta", meta=200.0),
            BackfillItem("id3", "gamma", meta=300.0),
            BackfillItem("id4", "delta", meta=400.0),
        ]

    async def _apply(updates: list[BackfillUpdate]) -> int:
        applied.extend(updates)
        return len(updates)

    # Respects limit=3 and filters out corrupt blob for id2
    count = await run_vector_backfill(emb, _select, _apply, limit=3, purpose="test_backfill")
    assert count == 2
    assert emb.seen == [["alpha", "beta", "gamma"]]
    assert [(u.item_id, u.vector, u.meta) for u in applied] == [
        ("id1", valid_a, 100.0),
        ("id3", valid_c, 300.0),
    ]

    # Guard rails: None embedder, non-positive limit, empty candidates
    assert await run_vector_backfill(None, _select, _apply, limit=3) == 0
    assert await run_vector_backfill(emb, _select, _apply, limit=0) == 0
    assert await run_vector_backfill(emb, [], _apply, limit=5) == 0


async def test_embed_one_and_texts_safe_fallback_and_error_isolation():
    vec = pack_semantic_vector([1.0, 0.0])

    class _OnlySingle:
        def embed_one(self, text):
            return vec if text == "ok" else b"bad"

    class _OnlyBatch:
        async def embed_texts(self, texts):
            return [vec for _ in texts]

    class _Broken:
        async def embed_one(self, text, **kwargs):
            raise RuntimeError("boom")

        async def embed_texts(self, texts, **kwargs):
            raise RuntimeError("boom")

    assert await embed_one_safe(_OnlySingle(), "ok") == vec
    assert await embed_one_safe(_OnlySingle(), "bad") is None
    assert await embed_texts_safe(_OnlySingle(), ["ok", "bad"]) == [vec, None]
    assert await embed_one_safe(_OnlyBatch(), "hello") == vec
    assert await embed_one_safe(_Broken(), "hello") is None
    assert await embed_texts_safe(_Broken(), ["a", "b"]) == [None, None]
    assert await embed_one_safe(_OnlyBatch(), "   ") is None


# ---------------------------------------------------------------------------
# 8. MemoryHub.recall_context decomposed helper edge cases
# ---------------------------------------------------------------------------


async def test_memory_hub_recall_context_unknown_mode_and_error_isolation(settings, message):
    class _FailingNotebook:
        def for_message(self, _msg):
            raise RuntimeError("notebook boom")

    class _FailingCloud:
        def for_message(self, _msg, _query, **_kwargs):
            raise RuntimeError("cloud boom")

    class _FailingLedger:
        async def read(self, **_kwargs):
            raise RuntimeError("ledger boom")

    class _FailingOwnerMem:
        async def recall(self, *_args, **_kwargs):
            raise RuntimeError("owner_mem boom")

    s = settings.model_copy(update={"enable_antigravity_memory": True})
    fake_svc = SimpleNamespace(
        s=s,
        store=None,
        sessions=None,
        owner_memory=_FailingOwnerMem(),
        cloud_memory=_FailingCloud(),
        identity=None,
        notebook=_FailingNotebook(),
        public_memory=None,
        event_ledger=_FailingLedger(),
        secrets=[],
    )
    hub = MemoryHub(s, fake_svc)

    # Unknown mode returns {} and does not increment recall counter.
    assert await hub.recall_context(message, "hello", mode="unknown") == {}  # type: ignore[arg-type]
    assert hub.status_counts()["recalls"] == 0

    # Voice & screen modes gracefully swallow subsystem failures and still complete recall.
    assert await hub.recall_context(message, "hello", mode="voice") == {}
    assert await hub.recall_context(message, "hello", mode="screen") == {}
    assert hub.status_counts()["recalls"] == 2
