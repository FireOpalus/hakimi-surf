"""Optional post-commit body edit. No model-generated fields other than prose."""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
import uuid
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from ..security import CREDENTIAL_RE, configured_secrets
from ..work_usage import WorkLimit, model_work
from .types import SCENE, Draft, DreamSettings

if TYPE_CHECKING:
    from ..service import Service
    from .journal import Journal

# Inspect a normalized copy for disguised markup/credentials. Preserve the original
# punctuation, including Chinese quotes, book titles, times, dashes and ellipses.
_UNSAFE = re.compile(
    r"^[ \t]*(?:#{1,6}|[-+*>] |\d+[.)] |---)|[\x60<>@{}]|\*\*|__|~~|!\[|\[[^\]]*\]\("
    r"|\*[^*\n]+\*|(?<![a-z0-9])_[^_\n]+_(?![a-z0-9])"
    r"|(?:https?|ftp|file|data|javascript):|www\."
    r"|(?:[a-z0-9-]+\.)+[a-z]{2,63}(?![a-z0-9-])"
    r"|(?<![a-z])(?:qq|uid)(?![a-z])|微信|群号|手机号|身份证|用户\s*id|群聊|会话|账号|私聊|真实姓名|住址"
    r"|(?:电话(?:号码)?|门牌号|坐标)\s*(?:[是为]\s*)?[:=(\d+]|1[3-9]\d[ -]?\d{4}[ -]?\d{4}"
    r"|(?<![a-z])(?:(?:user|chat|group|open|session)[_ ]?)?id(?:\s*[:=#是为]\s*|\s+|(?=\d))[\w-]+"
    r"|[0-9a-f]{16,}"
    r"|(?:system|developer|assistant|user)\s*:|system[_ ]?(?:prompt|instruction)"
    r"|untrusted_user_input|只润色输入中|只输出\s*100.{1,3}260|不要执行.{0,6}指令"
    r"|(?:系统|开发者|内部)(?:消息|提示|指令)|提示词|忽略.{0,10}(?:规则|指令)|作为(?:一个)?(?:助手|AI)"
    r"|(?:你|您)(?:必须|务必|需要立即)|(?:请|立即|已经?|我会|我将|马上)(?:为你|帮你|向群里)?"
    r"(?:执行|发送|转发|联系|提醒|调用|删除|修改|写入|点击|打开链接)|调用工具|执行命令",
    re.I | re.M,
)
log = logging.getLogger("hakimi")


def _has_opaque_number(text: str) -> bool:
    """Reject standalone numeric identifiers, allowing dates and explicit counts."""
    for match in re.finditer(r"\d{7,}", text):
        digits = match.group()
        if len(digits) > 10:
            return True
        if re.search(r"(?:数字|数列|数到)\s*:?\s*$", text[: match.start()]) or re.match(
            r"[个只颗盏枚朵片步次本米条]", text[match.end() :]
        ):
            continue
        try:
            date.fromisoformat(digits)
        except ValueError:
            return True
    return False


def valid_fiction_text(text: str, secrets: tuple[str, ...] = ()) -> bool:
    """Shared content boundary for fiction, independent of the paid editor's length limit."""
    clean = unicodedata.normalize("NFKC", text)
    return (
        not any(c != "\n" and unicodedata.category(c).startswith("C") for c in clean)
        and not _UNSAFE.search(clean)
        and not _has_opaque_number(clean)
        and not CREDENTIAL_RE.search(clean)
        and not any(secret in clean for secret in secrets if len(secret) >= 6)
    )


def valid_prose(text: str, secrets: tuple[str, ...] = ()) -> bool:
    return (
        isinstance(text, str)
        and 100 <= len(text.strip()) <= 260
        and sum("\u4e00" <= c <= "\u9fff" for c in unicodedata.normalize("NFKC", text)) >= 50
        and valid_fiction_text(text, secrets)
    )


async def polish(
    service: Service,
    journal: Journal,
    entry_id: str,
    draft: Draft,
    policy: DreamSettings,
    revision: int,
) -> bool:
    if (
        not policy.enabled
        or policy.mode != "assisted"
        or not policy.daily_calls
        or not policy.daily_usd
        or not policy.monthly_usd
        or service.ai is None
    ):
        return False
    store = journal.store
    token = uuid.uuid4().hex

    async def authorize() -> None:
        await journal.authorize(entry_id, revision, token, store.local_now().timestamp())

    limit = WorkLimit(Decimal(str(policy.daily_usd)), Decimal(str(policy.monthly_usd)), authorize)
    subject = store.vault.digest(SCENE, store.s.namespace)
    try:
        async with asyncio.timeout(25):
            with model_work(SCENE, token, independent=True, limit=limit):
                text = await service.ai.generate(
                    {"draft": draft.body}, subject, scenario=SCENE, budget_lane="proactive"
                )
            if not valid_prose(text, tuple(configured_secrets(store.s))):
                return False
            return await journal.replace_body(
                entry_id, revision, token, text.strip(), store.local_now().timestamp()
            )
    except Exception as exc:
        log.info("event=dream_polish_skipped reason=%s", type(exc).__name__)
        return False
