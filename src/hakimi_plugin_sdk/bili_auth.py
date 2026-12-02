"""Pure-stdlib Bilibili Web QR login, Cookie auto-refresh, and QR matrix encoder.

Must remain free of ``hakimi.*`` and third-party crypto/QR dependencies so it
works cleanly inside the minimal ``plugins/Dockerfile`` container.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

PASSPORT_ORIGIN = "https://passport.bilibili.com"
WEB_ORIGIN = "https://www.bilibili.com"
QR_GENERATE_PATH = "/x/passport-login/web/qrcode/generate"
QR_POLL_PATH = "/x/passport-login/web/qrcode/poll"
COOKIE_INFO_PATH = "/x/passport-login/web/cookie/info"
COOKIE_REFRESH_PATH = "/x/passport-login/web/cookie/refresh"
COOKIE_CONFIRM_PATH = "/x/passport-login/web/confirm/refresh"
CORRESPOND_PREFIX = "/correspond/1/"

COOKIE_REFRESH_CHECK_INTERVAL = 6 * 3600.0
QR_SESSION_TTL_SECONDS = 180.0

QR_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
REFRESH_CSRF_RE = re.compile(r'<div\s+id="1-name">([A-Za-z0-9_-]{16,128})</div>')
_COOKIE_EXTRACT_MAP = {
    "SESSDATA": "sessdata",
    "bili_jct": "bili_jct",
    "buvid3": "buvid3",
    "buvid4": "buvid4",
}

PASSPORT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

# Fixed 1024-bit RSA public key published by Bilibili Web for CorrespondPath.
CORRESPOND_RSA_MODULUS_HEX = (
    "cb81dd8e02470656da04dd38544446e2a3412051cfe9adc6a330a5ef90228509"
    "684960970b91c3360ca29c49e1690ff8fa068cb9dfc6179d1e9585cb9424e847"
    "db1ef59f33e37dd4dca8ccfb7631ee9b4a92640d00c8204300152a0ab7cd8028"
    "89d3445aec69918fe6022b534912e7b095be3424dad1ba81145e969b533181f1"
)
CORRESPOND_RSA_MODULUS = int(CORRESPOND_RSA_MODULUS_HEX, 16)
CORRESPOND_RSA_EXPONENT = 65537
_SHA256_EMPTY_DIGEST = hashlib.sha256(b"").digest()


# ---------------------------------------------------------------------------
# RFC 8017 RSAES-OAEP-SHA256 CorrespondPath & passport helpers
# ---------------------------------------------------------------------------


def _mgf1_sha256(seed: bytes, mask_len: int) -> bytes:
    h_len = 32
    chunks: list[bytes] = []
    for counter in range(math.ceil(mask_len / h_len)):
        chunks.append(hashlib.sha256(seed + counter.to_bytes(4, "big")).digest())
    return b"".join(chunks)[:mask_len]


def rsa_oaep_sha256_encrypt(
    message: bytes,
    *,
    modulus: int = CORRESPOND_RSA_MODULUS,
    exponent: int = CORRESPOND_RSA_EXPONENT,
    seed: bytes | None = None,
) -> bytes:
    """Encrypt ``message`` with RFC 8017 RSAES-OAEP (SHA-256 / MGF1-SHA-256 / empty label)."""
    k = (modulus.bit_length() + 7) // 8
    h_len = 32
    if len(message) > k - 2 * h_len - 2:
        raise ValueError("message too long for RSA-OAEP modulus")
    if seed is None:
        seed_bytes = os.urandom(h_len)
    else:
        if len(seed) != h_len:
            raise ValueError("OAEP seed must be 32 bytes")
        seed_bytes = seed
    ps = b"\x00" * (k - len(message) - 2 * h_len - 2)
    db = _SHA256_EMPTY_DIGEST + ps + b"\x01" + message
    db_mask = _mgf1_sha256(seed_bytes, k - h_len - 1)
    masked_db = bytes(a ^ b for a, b in zip(db, db_mask, strict=True))
    seed_mask = _mgf1_sha256(masked_db, h_len)
    masked_seed = bytes(a ^ b for a, b in zip(seed_bytes, seed_mask, strict=True))
    em = b"\x00" + masked_seed + masked_db
    c_int = pow(int.from_bytes(em, "big"), exponent, modulus)
    return c_int.to_bytes(k, "big")


def correspond_path(timestamp_ms: int, *, seed: bytes | None = None) -> str:
    """Compute Bilibili's 256-hex-char CorrespondPath for ``refresh_<timestamp_ms>``."""
    if isinstance(timestamp_ms, bool) or not isinstance(timestamp_ms, int) or timestamp_ms <= 0:
        raise ValueError("invalid_timestamp_ms")
    return rsa_oaep_sha256_encrypt(f"refresh_{timestamp_ms}".encode("ascii"), seed=seed).hex()


def extract_refresh_csrf(html: str) -> str | None:
    """Extract Bilibili ``refresh_csrf`` token from ``/correspond/1/<path>`` HTML."""
    if not isinstance(html, str) or not html:
        return None
    match = REFRESH_CSRF_RE.search(html)
    return match.group(1) if match else None


def is_valid_token_value(value: Any, *, max_len: int = 4096) -> bool:
    """Return True if value is a non-empty printable ASCII cookie/token without semicolons."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_len
        and not any(ord(ch) < 33 or ord(ch) > 126 or ch in ";\r\n" for ch in value)
    )


def extract_bili_set_cookies(set_cookie_headers: list[str]) -> dict[str, str]:
    """Parse Bilibili credential cookies from HTTP ``Set-Cookie`` headers."""
    found: dict[str, str] = {}
    for header in set_cookie_headers:
        if not isinstance(header, str) or "=" not in header:
            continue
        pair = header.split(";", 1)[0].strip()
        if "=" not in pair:
            continue
        name, raw_val = pair.split("=", 1)
        canonical = _COOKIE_EXTRACT_MAP.get(name.strip())
        if canonical is None:
            continue
        val = raw_val.strip()
        if is_valid_token_value(val):
            found[canonical] = val
    return found


def extract_bili_url_cookies(raw_url: Any) -> dict[str, str]:
    """Fallback extractor for Bilibili QR poll redirect URL query parameters."""
    if not isinstance(raw_url, str) or not raw_url:
        return {}
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return {}
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not (
        host.endswith(".bilibili.com") or host == "bilibili.com" or host.endswith(".biligame.com")
    ):
        return {}
    qs = parse_qs(parsed.query, keep_blank_values=False)
    found: dict[str, str] = {}
    for raw_name, canonical in _COOKIE_EXTRACT_MAP.items():
        vals = qs.get(raw_name)
        if vals and is_valid_token_value(vals[0]):
            found[canonical] = vals[0]
    return found


ALLOWED_QR_HOSTS = frozenset({"passport.bilibili.com", "account.bilibili.com"})


def validate_qr_url(raw_url: Any) -> str | None:
    """Verify Bilibili QR login URL stays strictly on official Bilibili auth hosts."""
    if not isinstance(raw_url, str) or not raw_url or len(raw_url) > 512:
        return None
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in raw_url):
        return None
    try:
        parsed = urlsplit(raw_url)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").lower() not in ALLOWED_QR_HOSTS
        or port not in {None, 443}
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return raw_url


# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 QR Code Matrix Encoder (Byte mode, ECC-L, V1-V10)
# ---------------------------------------------------------------------------

# Version -> (total_data_cw, ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
_QR_L_SPEC: dict[int, tuple[int, int, int, int, int, int]] = {
    1: (19, 7, 1, 19, 0, 0),
    2: (34, 10, 1, 34, 0, 0),
    3: (55, 15, 1, 55, 0, 0),
    4: (80, 20, 1, 80, 0, 0),
    5: (108, 26, 1, 108, 0, 0),
    6: (136, 18, 2, 68, 0, 0),
    7: (156, 20, 2, 78, 0, 0),
    8: (194, 24, 2, 97, 0, 0),
    9: (232, 30, 2, 116, 0, 0),
    10: (274, 18, 2, 68, 2, 69),
}

_QR_ALIGN_CENTERS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}

# Precomputed 15-bit format info for ECC-L (01) and masks 0..7 (ISO/IEC 18004 Annex C)
_QR_FORMAT_L: tuple[int, ...] = (
    0x77C4,
    0x72F3,
    0x7DAA,
    0x789D,
    0x662F,
    0x6318,
    0x6C41,
    0x6976,
)

# Precomputed 18-bit version info for V7..V10 (ISO/IEC 18004 Annex D)
_QR_VERSION_INFO: dict[int, int] = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
}


def _gf_mul(x: int, y: int) -> int:
    res = 0
    for _ in range(8):
        if y & 1:
            res ^= x
        hi = x & 0x80
        x = (x << 1) & 0xFF
        if hi:
            x ^= 0x1D
        y >>= 1
    return res


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(poly) + 1)
        for i, coeff in enumerate(poly):
            nxt[i] ^= coeff
            nxt[i + 1] ^= _gf_mul(coeff, root)
        poly = nxt
        root = _gf_mul(root, 2)
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(ec_len):
            rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _qr_mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _qr_penalty(grid: list[list[int]]) -> int:
    n = len(grid)
    score = 0
    # Rule 1: runs of 5+ same-colored modules in rows and columns
    for r in range(n):
        run_c = 1
        for c in range(1, n):
            if grid[r][c] == grid[r][c - 1]:
                run_c += 1
            else:
                if run_c >= 5:
                    score += run_c - 2
                run_c = 1
        if run_c >= 5:
            score += run_c - 2
    for c in range(n):
        run_r = 1
        for r in range(1, n):
            if grid[r][c] == grid[r - 1][c]:
                run_r += 1
            else:
                if run_r >= 5:
                    score += run_r - 2
                run_r = 1
        if run_r >= 5:
            score += run_r - 2
    # Rule 2: 2x2 blocks
    for r in range(n - 1):
        for c in range(n - 1):
            v = grid[r][c]
            if v == grid[r][c + 1] == grid[r + 1][c] == grid[r + 1][c + 1]:
                score += 3
    # Rule 3: finder-like patterns in rows/cols
    pat1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(n):
        row = grid[r]
        for c in range(n - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat1 or seg == pat2:
                score += 40
    for c in range(n):
        for r in range(n - 10):
            seg = tuple(grid[r + k][c] for k in range(11))
            if seg == pat1 or seg == pat2:
                score += 40
    # Rule 4: dark ratio balance
    dark = sum(sum(row) for row in grid)
    pct = (dark * 100) // (n * n)
    score += (abs(pct - 50) // 5) * 10
    return score


def encode_qr_matrix(text: str) -> list[str]:
    """Encode UTF-8 text into a standard ISO/IEC 18004 QR matrix (list of '0'/'1' rows)."""
    payload = text.encode("utf-8")
    version = 0
    for ver in range(1, 11):
        total_data_cw = _QR_L_SPEC[ver][0]
        count_bits = 8 if ver <= 9 else 16
        max_bytes = (total_data_cw * 8 - 4 - count_bits) // 8
        if len(payload) <= max_bytes:
            version = ver
            break
    if version == 0:
        raise ValueError("qr_payload_too_long")

    total_data_cw, ec_len, g1_blocks, g1_cw, g2_blocks, g2_cw = _QR_L_SPEC[version]
    count_bits = 8 if version <= 9 else 16

    # Build bit stream: Byte mode (0100) + length + payload + terminator + pad
    bits: list[int] = [0, 1, 0, 0]
    for shift in range(count_bits - 1, -1, -1):
        bits.append((len(payload) >> shift) & 1)
    for b in payload:
        for shift in range(7, -1, -1):
            bits.append((b >> shift) & 1)
    max_data_bits = total_data_cw * 8
    bits.extend([0] * min(4, max_data_bits - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)
    data_cw = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)]
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    # Split into RS blocks & compute EC codewords
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for count, blk_len in ((g1_blocks, g1_cw), (g2_blocks, g2_cw)):
        for _ in range(count):
            blk = data_cw[pos : pos + blk_len]
            pos += blk_len
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    # Interleave data codewords then EC codewords
    stream_cw: list[int] = []
    max_blk_len = max(len(b) for b in data_blocks)
    for i in range(max_blk_len):
        for blk in data_blocks:
            if i < len(blk):
                stream_cw.append(blk[i])
    for i in range(ec_len):
        for ec in ec_blocks:
            stream_cw.append(ec[i])

    stream_bits: list[int] = []
    for cw in stream_cw:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)

    # Construct module grid with function patterns marked as reserved
    size = 17 + 4 * version
    base = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            base[r][c] = val
            reserved[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, 1 if (in_outer and (on_border or in_center)) else 0)

    # Timing patterns
    for i in range(8, size - 8):
        set_func(6, i, 1 - (i % 2))
        set_func(i, 6, 1 - (i % 2))

    # Alignment patterns (skip only the 3 corner finder overlaps, not timing lines)
    centers = _QR_ALIGN_CENTERS[version]
    for ar in centers:
        for ac in centers:
            if (
                (ar == centers[0] and ac == centers[0])
                or (ar == centers[0] and ac == centers[-1])
                or (ar == centers[-1] and ac == centers[0])
            ):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (max(abs(dr), abs(dc)) != 1) else 0
                    set_func(ar + dr, ac + dc, val)

    # Reserve format info areas + fixed dark module
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True
    set_func(4 * version + 9, 8, 1)

    # Version info for V7..V10
    if version >= 7:
        vinfo = _QR_VERSION_INFO[version]
        for i in range(18):
            bit = (vinfo >> i) & 1
            a, b = divmod(i, 3)
            set_func(a, size - 11 + b, bit)
            set_func(size - 11 + b, a, bit)

    # Place data bits in upward/downward 2-column zig-zag
    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[r][c]:
                    base[r][c] = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                    bit_idx += 1
        col -= 2
        upward = not upward

    def apply_format(grid: list[list[int]], mask: int) -> None:
        fmt = _QR_FORMAT_L[mask]
        # Top-left copy (MSB at index 0 -> (8,0) .. (0,8))
        coords_a = [
            (8, 0),
            (8, 1),
            (8, 2),
            (8, 3),
            (8, 4),
            (8, 5),
            (8, 7),
            (8, 8),
            (7, 8),
            (5, 8),
            (4, 8),
            (3, 8),
            (2, 8),
            (1, 8),
            (0, 8),
        ]
        # Bottom-left & top-right copy
        coords_b = [
            (size - 1, 8),
            (size - 2, 8),
            (size - 3, 8),
            (size - 4, 8),
            (size - 5, 8),
            (size - 6, 8),
            (size - 7, 8),
            (8, size - 8),
            (8, size - 7),
            (8, size - 6),
            (8, size - 5),
            (8, size - 4),
            (8, size - 3),
            (8, size - 2),
            (8, size - 1),
        ]
        for idx in range(15):
            bit = (fmt >> (14 - idx)) & 1
            ra, ca = coords_a[idx]
            rb, cb = coords_b[idx]
            grid[ra][ca] = bit
            grid[rb][cb] = bit

    best_grid: list[list[int]] | None = None
    best_penalty = 10**9
    for mask in range(8):
        cand = [
            [
                base[r][c] ^ (1 if (not reserved[r][c] and _qr_mask_bit(mask, r, c)) else 0)
                for c in range(size)
            ]
            for r in range(size)
        ]
        apply_format(cand, mask)
        pen = _qr_penalty(cand)
        if pen < best_penalty:
            best_penalty = pen
            best_grid = cand

    assert best_grid is not None
    return ["".join("1" if v else "0" for v in row) for row in best_grid]


__all__ = [
    "COOKIE_CONFIRM_PATH",
    "COOKIE_INFO_PATH",
    "COOKIE_REFRESH_CHECK_INTERVAL",
    "COOKIE_REFRESH_PATH",
    "CORRESPOND_PREFIX",
    "CORRESPOND_RSA_EXPONENT",
    "CORRESPOND_RSA_MODULUS",
    "CORRESPOND_RSA_MODULUS_HEX",
    "PASSPORT_HEADERS",
    "PASSPORT_ORIGIN",
    "QR_GENERATE_PATH",
    "QR_KEY_RE",
    "QR_POLL_PATH",
    "QR_SESSION_TTL_SECONDS",
    "REFRESH_CSRF_RE",
    "WEB_ORIGIN",
    "correspond_path",
    "encode_qr_matrix",
    "extract_bili_set_cookies",
    "extract_bili_url_cookies",
    "extract_refresh_csrf",
    "is_valid_token_value",
    "rsa_oaep_sha256_encrypt",
    "validate_qr_url",
]
