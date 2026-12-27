"""Credential checks shared by the Hands plugin and the host reading older state."""

import re
import unicodedata

_SENSITIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}\b", re.IGNORECASE)),
    (
        "cookie_or_env_secret",
        re.compile(
            r"\b(?:SESSDATA|BILI_JCT|API_SERVER_KEY|ADMIN_TOKEN|HAKIMI_PLUGIN_[A-Z0-9_]+_TOKEN)\s*=",
            re.IGNORECASE,
        ),
    ),
    ("credential", re.compile(r"(?:密钥|密码)\s*[:=]\s*\S{6,}")),
)

_CREDENTIAL_KV_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?P<key>api[_ -]?key|password|passwd|pwd|token|secret|sessdata|bili_jct|"
    r"""buvid[34]|authorization)["']?\s*[:=]\s*["']?(?P<val>[^\s,;}"'\]]+)""",
    re.IGNORECASE,
)

_BENIGN_CREDENTIAL_VALUES = frozenset(
    {
        "none",
        "null",
        "false",
        "true",
        "n/a",
        "na",
        "empty",
        "unset",
        "public",
        "anonymous",
        "unknown",
        "bearer",
    }
)


def _is_benign_credential_value(key: str, val: str) -> bool:
    cleaned = val.strip().strip("\"'")
    if len(cleaned) < 6:
        return True
    low = cleaned.lower()
    if low in _BENIGN_CREDENTIAL_VALUES:
        return True
    if cleaned.startswith(("<", "$", "¥", "€", "£")):
        return True
    if key.lower() == "pwd" and cleaned.startswith(("/", "./", "../", "~")):
        return True
    return False


def detect_sensitive_goal(text: str) -> str | None:
    """Return a short reason code if `text` appears to contain raw credentials/secrets."""
    if not text:
        return None
    text = unicodedata.normalize("NFKC", text)
    if text.strip() in {"[REDACTED]", "[已隐去]"}:
        return "masked_secret"
    for code, pat in _SENSITIVE_PATTERNS:
        if pat.search(text):
            return code
    for match in _CREDENTIAL_KV_RE.finditer(text):
        if not _is_benign_credential_value(match.group("key"), match.group("val")):
            return "credential"
    return None
