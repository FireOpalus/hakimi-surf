"""Owner chat action discovery, validation, and background dispatch mixin for `Service`."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .bot_server import is_persona_owner
from .models import FileRef, ImageRef, Message, delivery_guard, is_forwarded_origin
from .modules.actions import ActionCall, reject_reason
from .outbound_actions import ChatActionTrigger
from .security import Rejected, authorize
from .session_manager import session_epoch
from .social import owner_target_scope
from .social_speak import resolve_social_message

log = logging.getLogger("hakimi")

_LEARN_SONG_ACTION_NAME = "song_studio.learn_song"
_SWITCH_SONG_VERSION_ACTION_NAME = "song_studio.switch_version"
_CONTEXT_BVID_RE = re.compile(r"(?<![A-Za-z0-9_])(BV[1-9A-HJ-NP-Za-km-z]{10})(?![A-Za-z0-9_])")
_EXACT_BVID_RE = re.compile(r"^BV[1-9A-HJ-NP-Za-km-z]{10}\Z")
_ATTACHMENTS_STAGE_RPC = "attachments.stage"
_MAX_OWNER_TURN_ATTACHMENTS = 4
_MAX_OWNER_ATTACHMENT_FILE_BYTES = 10 * 1024 * 1024
_MAX_OWNER_ATTACHMENT_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_OWNER_ATTACHMENT_TOTAL_BYTES = 20 * 1024 * 1024
_HOT_RING_FILE_FALLBACK_SECONDS = 180
_REJECTED_ACTION_NOTICES = {
    "reply_scope_mismatch": "这次操作没有执行。请回到原会话处理，或在这里新建任务。",
    "fork_source_not_ready": "分叉没有启动。请等原工单首次执行成功后再试。",
    "fork_source_not_found": "分叉没有启动。原工单已过期或不存在。",
    "task_not_found": "这次操作没有执行。工单已过期或不存在。",
    "topic_not_found": "这次操作没有执行。当前会话没有找到这个专题订阅。",
    "task_already_running": "工单还在执行，本次追问没有加入队列。请等本轮完成后再试。",
    "task_dispatching": "工单正在派发，尚未关闭。请稍后再试。",
    "hands_busy": "当前执行中的任务已达上限，这次没有入队。请稍后再试。",
}
_HANDS_REJECTION_NOTICES = {
    "hands_unavailable": "双手模块暂时不可用，这次操作没有执行。请稍后再试。",
    "attachment_bind_failed": "附件未能交给双手模块，这次任务未启动。请重新上传附件后再试。",
    "sensitive_goal_blocked": "任务标题或内容疑似含有敏感凭证。请移除凭证后再试。",
    "topic_already_running": "这个专题正在巡查，本次没有重复入队。",
    "previous_run_active": ("旧巡查还在收尾，结果不会按新设置推送。本次巡查未入队，请稍后再试。"),
    "topic_cooldown": "距上次手动巡查不足两分钟，本次没有入队。请稍后再试。",
    "invalid_schedule": "专题没有保存。固定间隔须为 60–10080 分钟，每日或每周巡查请指定有效时间。",
    "topic_limit_reached": "专题数量已达上限。请删除不再需要的订阅后再试。",
    "topic_limit_or_budget": "专题没有保存。请精简目标或清理不再需要的订阅。",
    "hermes_unconfigured": "双手模块还未配置好，任务没有启动。请在管理台检查配置。",
}
_ATTACHMENT_MIME_BY_EXT: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".html": "text/html",
    ".htm": "text/html",
    ".xml": "application/xml",
    ".zip": "application/zip",
    ".py": "text/x-python",
    ".js": "text/javascript",
    ".ts": "text/typescript",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _is_quoted_origin(origin: str) -> bool:
    raw = str(origin or "").strip()
    if not raw:
        return False
    lower = raw.lower()
    return "引用" in raw or any(tok in lower for tok in ("quote", "reply"))


def _owner_turn_sources(message: Message, members: Sequence[Message] | None) -> list[Message]:
    # A merged message may inherit another member's reply metadata. Prefer
    # the original for both authorship and withdrawal checks.
    sources = list(members or ())
    if not any(m.event_id == message.event_id for m in sources):
        sources.append(message)
    return sources


def _detect_image_magic(raw: bytes) -> tuple[str, str] | None:
    if raw.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", ".jpg")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", ".png")
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ("image/gif", ".gif")
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ("image/webp", ".webp")
    return None


def _guess_file_mime(filename: str, raw: bytes) -> str:
    suffix = PurePosixPath(filename.lower()).suffix
    if suffix in _ATTACHMENT_MIME_BY_EXT:
        return _ATTACHMENT_MIME_BY_EXT[suffix]
    img_info = _detect_image_magic(raw)
    if img_info is not None:
        return img_info[0]
    if raw.startswith(b"%PDF-"):
        return "application/pdf"
    if raw.startswith(b"PK\x03\x04"):
        return "application/zip"
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _dedupe_attachment_name(name: str, used_lower: set[str]) -> str:
    clean = PurePosixPath(str(name or "").replace("\\", "/")).name.strip()[:96] or "attachment.bin"
    if clean.lower() not in used_lower:
        used_lower.add(clean.lower())
        return clean
    path = PurePosixPath(clean)
    stem = path.stem or "attachment"
    suffix = path.suffix
    for idx in range(2, 100):
        tag = f"_{idx}"
        candidate = f"{stem[: max(1, 96 - len(suffix) - len(tag))]}{tag}{suffix}"
        if candidate.lower() not in used_lower:
            used_lower.add(candidate.lower())
            return candidate
    fallback = f"att_{uuid.uuid4().hex[:8]}{suffix}"[:96]
    used_lower.add(fallback.lower())
    return fallback


class _LearnSongArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    title: str = Field(min_length=1, max_length=60, description="歌曲名称")
    artist: str = Field(default="", max_length=40, description="原唱歌手（可选）")
    tags: str = Field(default="", max_length=80, description="风格标签（可选）")
    source_bvid: str = Field(
        default="",
        max_length=240,
        description=(
            "可选：B站 BV 号（如 BV1oG4y1U77G）、B站/YouTube 视频链接或 candidate_id；"
            "主人直接给出原曲 BV 号或链接时必填，后台将定向抓取该视频音频开练"
        ),
    )
    engine: Literal["dual", "yingmusic_svc", "seed_vc", "rvc"] = Field(
        default="dual",
        description="翻唱引擎：dual（默认双引擎猫猫亲挑）/ yingmusic_svc / seed_vc / rvc",
    )
    ref_voice: str = Field(default="", max_length=160, description="参考干声文件名（可选）")
    pitch: int = Field(default=0, ge=-24, le=24, description="升降调半音数（-24..24，默认0）")
    auto_search: bool = Field(
        default=True,
        description="未附带音频或 BV 号时是否自动检索原版伴奏/原唱",
    )


class _SwitchSongVersionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    title: str = Field(min_length=1, max_length=60, description="歌单中的歌曲名称")
    take: str = Field(
        min_length=1,
        max_length=32,
        description="目标候选版本键或引擎名（如 yingmusic_svc / seed_vc / rvc）",
    )


def _compact_prop_schema(prop: Any) -> Any:
    """Keep only LLM-relevant schema cues (type/enum/items/description) to cut per-turn bloat."""
    if not isinstance(prop, dict):
        return prop
    compact: dict[str, Any] = {}
    if "type" in prop:
        compact["type"] = prop["type"]
    elif isinstance(prop.get("anyOf"), list):
        types = [
            str(branch["type"])
            for branch in prop["anyOf"]
            if isinstance(branch, dict) and branch.get("type")
        ]
        if types:
            compact["type"] = "|".join(dict.fromkeys(types))
    if isinstance(prop.get("enum"), list):
        compact["enum"] = list(prop["enum"])
    if isinstance(prop.get("items"), dict):
        item_type = prop["items"].get("type")
        if item_type:
            compact["items"] = item_type
    desc = prop.get("description")
    if isinstance(desc, str) and desc.strip():
        compact["description"] = desc.strip()
    return compact or dict(prop)


def _compact_action_arguments(raw_arguments: Any) -> tuple[dict[str, Any], list[str]]:
    """Extract compact property specs and required field names from Pydantic or JSON-Schema args."""
    model_json_schema = getattr(raw_arguments, "model_json_schema", None)
    if callable(model_json_schema):
        schema = model_json_schema()
        raw_props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        required_args = list(schema.get("required", ())) if isinstance(schema, dict) else []
    elif isinstance(raw_arguments, dict):
        if isinstance(raw_arguments.get("properties"), dict) and (
            raw_arguments.get("type") == "object"
            or "required" in raw_arguments
            or "additionalProperties" in raw_arguments
        ):
            raw_props = raw_arguments["properties"]
            raw_req = raw_arguments.get("required", ())
            required_args = list(raw_req) if isinstance(raw_req, (list, tuple)) else []
        else:
            raw_props = raw_arguments
            required_args = []
    else:
        return {}, []
    if not isinstance(raw_props, dict):
        return {}, required_args
    compact_props = {str(k): _compact_prop_schema(v) for k, v in raw_props.items()}
    return compact_props, required_args


class _ServiceOwnerActionsMixin:
    """Mixin managing owner-private chat-triggered module and song-studio actions."""

    def _owner_chat_policy(self, module: str, action: str, args: dict[str, Any]):
        policy = getattr(getattr(self, "plugin_bus", None), "owner_chat_policy", None)
        return policy(module, action, args) if callable(policy) else None

    def _collect_owner_chat_actions(self) -> list[dict[str, Any]]:
        engine = getattr(self, "life_engine", None)
        catalog = getattr(engine, "catalog", None)
        cfg = getattr(engine, "config", None)
        if engine is None or catalog is None or cfg is None or not cfg.enabled:
            return []
        action_modes = getattr(cfg, "action_modes", {}) or {}
        items: list[dict[str, Any]] = []
        for spec in sorted(catalog.actions.values(), key=lambda s: s.name):
            if "owner_chat" not in spec.origins or spec.social:
                continue
            owner_mod = catalog.owners.get(spec.name, "")
            if not owner_mod or catalog.inactive_reason(owner_mod):
                continue
            if action_modes.get(spec.name, "active") == "off":
                continue
            if spec.unavailable():
                continue
            args_props, required_args = _compact_action_arguments(spec.arguments)
            entry: dict[str, Any] = {
                "action_name": spec.name,
                "description": spec.description,
                "arguments": args_props,
            }
            if required_args:
                entry["required"] = required_args
            modules = getattr(self, "modules", None)
            mod = (
                modules.get(owner_mod) if modules is not None and hasattr(modules, "get") else None
            )
            if bool(getattr(mod, "accepts_turn_attachments", False)):
                policy = self._owner_chat_policy(owner_mod, spec.name, {})
                if policy is None or policy.accepts_attachments:
                    entry["accepts_attachments"] = True
            items.append(entry)
            if len(items) >= 12:
                break
        if (
            len(items) < 12
            and action_modes.get(_LEARN_SONG_ACTION_NAME, "active") != "off"
            and getattr(self, "songs", None) is not None
            and getattr(self, "colab_compute", None) is not None
            and self.colab_compute.configured()
            and not any(item["action_name"] == _LEARN_SONG_ACTION_NAME for item in items)
        ):
            learn_props, learn_req = _compact_action_arguments(_LearnSongArgs)
            items.append(
                {
                    "action_name": _LEARN_SONG_ACTION_NAME,
                    "description": (
                        "用 Colab 学唱一首新歌并加入歌单"
                        "（默认双引擎亲听自选；支持附带音频、直接填入主人给出的 B 站 BV 号或 "
                        "B 站/YouTube 视频链接 `source_bvid` 定向抓取原曲，或自动检索原曲）"
                    ),
                    "arguments": learn_props,
                    "required": learn_req,
                }
            )
            items.sort(key=lambda item: item["action_name"])
        songs_lib = getattr(self, "songs", None)
        has_switchable = (
            callable(getattr(songs_lib, "has_switchable_takes", None))
            and songs_lib.has_switchable_takes()
        )
        if (
            len(items) < 12
            and action_modes.get(_SWITCH_SONG_VERSION_ACTION_NAME, "active") != "off"
            and has_switchable
            and not any(item["action_name"] == _SWITCH_SONG_VERSION_ACTION_NAME for item in items)
        ):
            switch_props, switch_req = _compact_action_arguments(_SwitchSongVersionArgs)
            items.append(
                {
                    "action_name": _SWITCH_SONG_VERSION_ACTION_NAME,
                    "description": "将歌单中某首多版本曲目的当前默认播放版本切换为指定候选版",
                    "arguments": switch_props,
                    "required": switch_req,
                }
            )
            items.sort(key=lambda item: item["action_name"])
        return items

    @staticmethod
    def _safe_action_reason(raw: Any, *, fallback: str = "rejected") -> str:
        text = str(raw or "").strip()
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", text):
            return text
        return fallback

    def _spawn_owner_chat_action(
        self,
        trigger: ChatActionTrigger,
        *,
        context_message: Message | None = None,
        context_members: Sequence[Message] | None = None,
        reply_epoch: int | None = None,
    ) -> asyncio.Task[None]:
        members_snapshot = list(context_members) if context_members is not None else None
        return self.background(
            self._run_owner_chat_action(
                trigger,
                context_message=context_message,
                context_members=members_snapshot,
                reply_epoch=reply_epoch,
            )
        )

    async def _run_learn_song_owner_action(
        self,
        trigger: ChatActionTrigger,
        engine: Any,
        cfg: Any,
        *,
        still_valid: Callable[[], Awaitable[bool]],
        context_message: Message | None = None,
    ) -> None:
        if context_message is not None and not is_persona_owner(context_message, self.s):
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=owner_only",
                _LEARN_SONG_ACTION_NAME,
            )
            return
        if cfg.action_modes.get(_LEARN_SONG_ACTION_NAME, "active") == "off":
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=action_disabled",
                _LEARN_SONG_ACTION_NAME,
            )
            return
        colab = getattr(self, "colab_compute", None)
        songs = getattr(self, "songs", None)
        if colab is None or not colab.configured() or songs is None:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip "
                "reason=colab_unconfigured",
                _LEARN_SONG_ACTION_NAME,
            )
            return
        parsed_args: dict[str, Any] = {}
        raw_args_json = trigger.arguments_json
        if isinstance(raw_args_json, str) and raw_args_json.strip():
            try:
                loaded = json.loads(raw_args_json)
            except (ValueError, TypeError):
                log.info(
                    "event=owner_chat_action_done action=%s status=not_dispatched "
                    "reason=invalid_action_arguments",
                    _LEARN_SONG_ACTION_NAME,
                )
                return
            if not isinstance(loaded, dict):
                log.info(
                    "event=owner_chat_action_done action=%s status=not_dispatched "
                    "reason=invalid_action_arguments",
                    _LEARN_SONG_ACTION_NAME,
                )
                return
            parsed_args = loaded
        try:
            args = _LearnSongArgs.model_validate(parsed_args)
        except ValidationError:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip "
                "reason=invalid_action_arguments",
                _LEARN_SONG_ACTION_NAME,
            )
            return
        title = args.title.strip().strip("《》").strip()
        if not title:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip "
                "reason=invalid_song_title",
                _LEARN_SONG_ACTION_NAME,
            )
            return

        audio_bytes: bytes | None = None
        audio_filename = ""
        if context_message is not None and context_message.files:
            for ref in context_message.files:
                try:
                    audio_bytes, audio_filename = await self.files.read_audio_attachment(
                        ref, context_message
                    )
                    break
                except Rejected as exc:
                    if str(exc) == "invalid_song_audio":
                        continue
                    log.info(
                        "event=owner_chat_action_done action=%s status=not_dispatched reason=%s",
                        _LEARN_SONG_ACTION_NAME,
                        self._safe_action_reason(exc, fallback="unavailable"),
                    )
                    return

        raw_source = args.source_bvid.strip()
        if not raw_source and audio_bytes is None and context_message is not None:
            msg_text = getattr(context_message, "text", "") or ""
            bv_match = _CONTEXT_BVID_RE.search(msg_text)
            if bv_match:
                raw_source = bv_match.group(1)
            else:
                for vid in getattr(context_message, "video_ids", ()) or ():
                    if isinstance(vid, str):
                        cand = vid.strip()
                        if _EXACT_BVID_RE.fullmatch(cand):
                            raw_source = cand
                            break

        try:
            req_kwargs: dict[str, Any] = {
                "artist": args.artist.strip(),
                "tags": args.tags.strip(),
                "engine": args.engine,
                "pitch": args.pitch,
                "audio_bytes": audio_bytes,
                "audio_filename": audio_filename,
                "auto_search": args.auto_search,
                "requester": "owner_chat",
            }
            if raw_source:
                req_kwargs["candidate_id"] = raw_source
            if args.ref_voice.strip():
                req_kwargs["ref_voice"] = args.ref_voice.strip()
            if not await still_valid():
                return
            await songs.request_learn_song(title, **req_kwargs)
        except Rejected as exc:
            reason = self._safe_action_reason(exc)
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=%s",
                _LEARN_SONG_ACTION_NAME,
                reason,
            )
            prep_notices = {
                "invalid_song_source": (
                    f"准备学《{title}》时发现指定的原曲 BV 号或视频链接格式无效"
                    "（未创建 Colab 作业），请核对 B 站 BV 号（如 BV1oG4y1U77G）或 "
                    "B 站/YouTube 视频链接后再发给我喵~"
                ),
                "source_not_found": (
                    f"刚刚帮 BOISER 找《{title}》的原曲没找到干净原版（未创建 Colab 作业），"
                    "可以把原曲音频或 B 站 BV 号直接发给我，或传到云盘 inbox/ 再开练喵~"
                ),
                "song_finder_remote_unavailable": (
                    f"独立找歌插件（song_finder）当前离线或不可用，暂时没法自动搜《{title}》"
                    "（未创建 Colab 作业），可以把原曲直接发给我或传到云盘 inbox/。"
                ),
                "all_providers_in_cooldown": (
                    f"独立找歌源当前触发风控冷却中，暂时没法自动搜《{title}》"
                    "（未创建 Colab 作业），请稍后再试或把原曲发给我。"
                ),
                "ref_voice_not_found": (
                    f"准备学《{title}》时没在云盘 models/ 里找到可用参考干声"
                    "（未创建 Colab 作业），请先在后台上传参考干声。"
                ),
                "song_drive_not_found": (
                    f"未在云盘 inbox/ 里找到《{title}》指定的原曲文件（未创建 Colab 作业）。"
                ),
                "download_too_large": (
                    f"检索到的《{title}》原曲超过体积上限（未创建 Colab 作业），"
                    "麻烦手动压缩后上传到 inbox/。"
                ),
            }
            notice_text = prep_notices.get(reason)
            proactive = getattr(self, "proactive", None)
            alert_fn = getattr(proactive, "alert", None) if proactive is not None else None
            if notice_text and callable(alert_fn):
                try:
                    await alert_fn(f"song_prep_{reason}_{uuid.uuid4().hex[:10]}", notice_text)
                except Exception:
                    pass
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "event=owner_chat_action_done action=%s status=not_dispatched reason=%s",
                _LEARN_SONG_ACTION_NAME,
                type(exc).__name__,
            )
            return

        log.info(
            "event=owner_chat_action_done action=%s status=done reason=queued",
            _LEARN_SONG_ACTION_NAME,
        )
        planner = getattr(engine, "planner", None)
        replan = getattr(planner, "request_replan", None)
        if callable(replan):
            try:
                await replan(delay_seconds=35.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def _run_switch_song_version_owner_action(
        self,
        trigger: ChatActionTrigger,
        cfg: Any,
        *,
        context_message: Message | None = None,
    ) -> None:
        if context_message is not None and not is_persona_owner(context_message, self.s):
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=owner_only",
                _SWITCH_SONG_VERSION_ACTION_NAME,
            )
            return
        if cfg.action_modes.get(_SWITCH_SONG_VERSION_ACTION_NAME, "active") == "off":
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=action_disabled",
                _SWITCH_SONG_VERSION_ACTION_NAME,
            )
            return
        songs = getattr(self, "songs", None)
        if songs is None or not hasattr(songs, "switch_take"):
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip "
                "reason=song_studio_unavailable",
                _SWITCH_SONG_VERSION_ACTION_NAME,
            )
            return
        parsed_args: dict[str, Any] = {}
        raw_args_json = trigger.arguments_json
        if isinstance(raw_args_json, str) and raw_args_json.strip():
            try:
                loaded = json.loads(raw_args_json)
            except (ValueError, TypeError):
                log.info(
                    "event=owner_chat_action_done action=%s status=not_dispatched "
                    "reason=invalid_action_arguments",
                    _SWITCH_SONG_VERSION_ACTION_NAME,
                )
                return
            if not isinstance(loaded, dict):
                log.info(
                    "event=owner_chat_action_done action=%s status=not_dispatched "
                    "reason=invalid_action_arguments",
                    _SWITCH_SONG_VERSION_ACTION_NAME,
                )
                return
            parsed_args = loaded
        try:
            args = _SwitchSongVersionArgs.model_validate(parsed_args)
        except ValidationError:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip "
                "reason=invalid_action_arguments",
                _SWITCH_SONG_VERSION_ACTION_NAME,
            )
            return
        title = args.title.strip().strip("《》").strip()
        if not title:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip "
                "reason=invalid_song_title",
                _SWITCH_SONG_VERSION_ACTION_NAME,
            )
            return
        try:
            await songs.switch_take(title, args.take.strip(), by_title=True)
        except Rejected as exc:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=%s",
                _SWITCH_SONG_VERSION_ACTION_NAME,
                self._safe_action_reason(exc),
            )
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "event=owner_chat_action_done action=%s status=not_dispatched reason=%s",
                _SWITCH_SONG_VERSION_ACTION_NAME,
                type(exc).__name__,
            )
            return
        log.info(
            "event=owner_chat_action_done action=%s status=done reason=switched",
            _SWITCH_SONG_VERSION_ACTION_NAME,
        )

    def _resolve_verified_reply_scope(self, context_message: Message | None) -> str:
        """Compute a server-verified reply scope from an authenticated Owner message."""
        if context_message is None or not is_persona_owner(context_message, self.s):
            return ""
        if context_message.kind == "private":
            return owner_target_scope(self.s, context_message.platform) or ""
        if context_message.kind == "group":
            candidate = f"{context_message.platform}:{context_message.conversation_id}"
            target_msg = resolve_social_message(
                self,
                candidate,
                event_id="owner_action_scope_check",
                created_at=float(getattr(context_message, "created_at", 0.0) or 0.0),
            )
            if target_msg is not None and authorize(target_msg, self.s):
                return candidate
        return ""

    def _is_owner_verified_attachment_ref(self, ref: Any, context_message: Message) -> bool:
        ref_sender_id = str(getattr(ref, "sender_id", "") or "").strip()
        origin = str(getattr(ref, "origin", "") or "").strip()
        # Forwarded node sender metadata is self-declared and unverified: always reject.
        if is_forwarded_origin(origin) or context_message.legacy_inline_forward:
            return False
        if _is_quoted_origin(origin) and (
            not ref_sender_id or context_message.legacy_expanded_reply
        ):
            return False
        # The enclosing message was checked against the exact bot and persona
        # binding. Legacy OneBot administrators do not share that identity.
        return not ref_sender_id or ref_sender_id == context_message.user_id

    def _is_excluded_attachment_image(self, context_message: Message, ref: ImageRef) -> bool:
        if getattr(ref, "is_sticker", False) or getattr(ref, "is_card_preview", False):
            return True
        origin = str(getattr(ref, "origin", "") or "").strip()
        if origin == "telegram_sticker" or "卡片" in origin or "card_preview" in origin.lower():
            return True
        sticker_check = getattr(self, "_is_sticker_candidate", None)
        if (
            callable(sticker_check)
            and getattr(self, "images", None) is not None
            and getattr(self, "store", None) is not None
            and getattr(self, "memes", None) is not None
        ):
            try:
                if sticker_check(context_message, ref):
                    return True
            except Exception:
                pass
        return False

    async def _collect_owner_turn_attachment_refs(
        self,
        context_message: Message | None,
        context_members: Sequence[Message] | None,
        *,
        recent_sources: dict[str, Message] | None = None,
    ) -> list[tuple[Literal["file", "image"], FileRef | ImageRef]]:
        """Collect strictly verified Owner-only files (first) and images for this turn."""
        if context_message is None or not is_persona_owner(context_message, self.s):
            return []
        pool = _owner_turn_sources(context_message, context_members)
        if not all(is_persona_owner(m, self.s) for m in pool):
            return []

        candidates: list[tuple[Literal["file", "image"], FileRef | ImageRef]] = []
        seen_files: set[str] = set()
        seen_images: set[str] = set()

        def blocks_fallback(msg: Message) -> bool:
            return bool(
                msg.blocks_file_fallback
                or any(
                    not self._is_owner_verified_attachment_ref(ref, msg)
                    for ref in (*msg.images, *msg.audios)
                )
            )

        rejected_media = False

        for msg in pool:
            for fref in getattr(msg, "files", ()) or ():
                if not isinstance(fref, FileRef):
                    continue
                ident = fref.identity
                if not ident or ident in seen_files:
                    continue
                if not self._is_owner_verified_attachment_ref(fref, msg):
                    rejected_media = True
                    continue
                seen_files.add(ident)
                candidates.append(("file", fref))

        for msg in pool:
            for iref in getattr(msg, "images", ()) or ():
                if not isinstance(iref, ImageRef):
                    continue
                ident = iref.identity
                if not ident or ident in seen_images:
                    continue
                if self._is_excluded_attachment_image(context_message, iref):
                    continue
                if not self._is_owner_verified_attachment_ref(iref, msg):
                    rejected_media = True
                    continue
                seen_images.add(ident)
                candidates.append(("image", iref))

        # Do not substitute an unrelated recent file for a refused attachment.
        if candidates or rejected_media or any(blocks_fallback(m) for m in pool):
            return candidates

        hot = getattr(self, "hot", None)
        recent_fn = getattr(hot, "recent_attachment_sources", None)
        if not callable(recent_fn):
            return []

        current_events = {m.event_id for m in pool if getattr(m, "event_id", "")}
        try:
            hot_items = recent_fn(
                context_message,
                max_age_seconds=_HOT_RING_FILE_FALLBACK_SECONDS,
                limit=8,
            )
        except Exception:
            return []

        recalled_fn = getattr(self, "recalled", None)
        hot_recalled_fn = getattr(hot, "recalled", None)
        for item in reversed(list(hot_items or ())):
            if not isinstance(item, Message):
                continue
            if item.event_id and item.event_id in current_events:
                continue
            if (
                item.platform != context_message.platform
                or item.user_id != context_message.user_id
                or item.kind != context_message.kind
                or item.conversation_id != context_message.conversation_id
            ):
                continue
            if not is_persona_owner(item, self.s):
                continue
            if callable(hot_recalled_fn) and hot_recalled_fn(context_message, item.event_id):
                continue
            if callable(recalled_fn):
                try:
                    if await recalled_fn([item]):
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    continue
            blocked = blocks_fallback(item)
            for fref in item.files:
                if not isinstance(fref, FileRef):
                    continue
                ident = fref.identity
                if not ident or ident in seen_files:
                    continue
                if not self._is_owner_verified_attachment_ref(fref, item):
                    blocked = True
                    continue
                seen_files.add(ident)
                candidates.append(("file", fref))
                if recent_sources is not None:
                    recent_sources[ident] = item
            if blocked:
                # Never walk past a refused upload to substitute older files.
                break
        return candidates

    async def _stage_owner_turn_attachments(
        self,
        owner_mod: str,
        context_message: Message,
        dispatch_sources: list[Message],
        still_valid: Callable[[], Awaitable[bool]],
    ) -> dict[str, Any] | None:
        """Stage verified attachments and retain their sources for the final dispatch check."""
        bus = getattr(self, "plugin_bus", None)
        if bus is None or not hasattr(bus, "invoke_rpc_blob"):
            return None
        recent_sources: dict[str, Message] = {}
        candidates = await self._collect_owner_turn_attachment_refs(
            context_message, dispatch_sources, recent_sources=recent_sources
        )
        if not candidates:
            return None

        batch_id = f"att_{uuid.uuid4().hex[:16]}"
        staged_items: list[dict[str, Any]] = []
        used_names: set[str] = set()
        total_bytes = 0
        files_reader = getattr(self, "files", None)
        images_loader = getattr(self, "images", None)

        for kind, ref in candidates:
            if (
                len(staged_items) >= _MAX_OWNER_TURN_ATTACHMENTS
                or total_bytes >= _MAX_OWNER_ATTACHMENT_TOTAL_BYTES
            ):
                break
            cap = min(
                _MAX_OWNER_ATTACHMENT_FILE_BYTES
                if kind == "file"
                else _MAX_OWNER_ATTACHMENT_IMAGE_BYTES,
                _MAX_OWNER_ATTACHMENT_TOTAL_BYTES - total_bytes,
            )
            if ref.file_size is not None and ref.file_size > cap:
                continue
            # A recent upload is not a turn participant. Track the selected
            # file's original message, including its own quote dependencies.
            if kind == "file" and (source := recent_sources.get(ref.identity)) is not None:
                dispatch_sources.append(source)
            if not await still_valid():
                return None
            try:
                if kind == "file":
                    assert isinstance(ref, FileRef)
                    if files_reader is None or not hasattr(files_reader, "read_raw_attachment"):
                        continue
                    raw, raw_name = await files_reader.read_raw_attachment(
                        ref, context_message, max_bytes=cap
                    )
                    safe_name = _dedupe_attachment_name(raw_name, used_names)
                    mime_type = _guess_file_mime(safe_name, raw)
                else:
                    assert isinstance(ref, ImageRef)
                    if images_loader is None or not hasattr(images_loader, "fetch_raw"):
                        continue
                    raw = await images_loader.fetch_raw(ref, max_bytes=cap)
                    if not raw or len(raw) > cap:
                        continue
                    img_info = _detect_image_magic(raw)
                    if img_info is None:
                        continue
                    mime_type, ext = img_info
                    safe_name = _dedupe_attachment_name(
                        f"image_{len(staged_items) + 1}{ext}", used_names
                    )

                if not raw or total_bytes + len(raw) > _MAX_OWNER_ATTACHMENT_TOTAL_BYTES:
                    continue
                if not await still_valid():
                    return None
                res = await bus.invoke_rpc_blob(
                    owner_mod,
                    _ATTACHMENTS_STAGE_RPC,
                    {
                        "batch_id": batch_id,
                        "filename": safe_name,
                        "mime_type": mime_type,
                        "kind": kind,
                        "index": len(staged_items),
                    },
                    blob=raw,
                    blob_mime_type=mime_type,
                    blob_filename=safe_name,
                    max_request_blob_bytes=_MAX_OWNER_ATTACHMENT_FILE_BYTES,
                    max_response_blob_bytes=0,
                    timeout=30.0,
                )
                data = res.data if isinstance(getattr(res, "data", None), dict) else {}
                if data.get("ok") is False:
                    log.info(
                        "event=owner_attachment_stage_skipped module=%s kind=%s reason=%s",
                        owner_mod,
                        kind,
                        self._safe_action_reason(data.get("reason"), fallback="stage_rejected"),
                    )
                    continue
                staged_name = str(data.get("filename") or safe_name)[:96]
                staged_mime = str(data.get("mime_type") or mime_type)[:96]
                raw_size = data.get("byte_size")
                staged_size = (
                    raw_size
                    if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size > 0
                    else len(raw)
                )
                staged_items.append(
                    {
                        "filename": staged_name,
                        "kind": str(data.get("kind") or kind)[:16],
                        "mime_type": staged_mime,
                        "byte_size": staged_size,
                    }
                )
                total_bytes += len(raw)
            except asyncio.CancelledError:
                raise
            except Rejected as exc:
                reason = self._safe_action_reason(exc, fallback="rejected")
                if reason == "plugin_dispatch_revoked":
                    raise
                log.info(
                    "event=owner_attachment_stage_skipped module=%s kind=%s reason=%s",
                    owner_mod,
                    kind,
                    reason,
                )
                if reason in {
                    "inbox_disabled",
                    "plugin_offline",
                    "plugin_disabled",
                    "plugin_scope_rejected",
                }:
                    break
            except Exception as exc:
                log.warning(
                    "event=owner_attachment_stage_skipped module=%s kind=%s reason=%s",
                    owner_mod,
                    kind,
                    type(exc).__name__,
                )

        if not staged_items:
            return None
        return {"batch_id": batch_id, "items": staged_items}

    async def _run_owner_chat_action(
        self,
        trigger: ChatActionTrigger,
        context_message: Message | None = None,
        *,
        context_members: Sequence[Message] | None = None,
        reply_epoch: int | None = None,
    ) -> None:
        raw_name = (trigger.action_name or "").strip()
        engine = getattr(self, "life_engine", None)
        catalog = getattr(engine, "catalog", None)
        cfg = getattr(engine, "config", None)
        if engine is None or catalog is None or cfg is None or not cfg.enabled:
            log.info(
                "event=owner_chat_action_done action=unknown status=gated_skip "
                "reason=engine_disabled"
            )
            return
        dispatch_sources = (
            _owner_turn_sources(context_message, context_members)
            if context_message is not None
            else []
        )
        # Recent uploads join the recall check, but were not members of
        # the original batch and may legitimately have been unaddressed.
        original_members = tuple(dispatch_sources)
        chat_epoch = (
            self.store.queue.platform_epoch(context_message.platform) if context_message else None
        )
        turn = self.hot.track_turn(context_message, dispatch_sources) if context_message else None

        def turn_allowed() -> bool:
            return (
                bool(engine.config.enabled)
                and not (turn and turn.revoked)
                and engine.config.action_modes.get(raw_name, "active") != "off"
                and (
                    context_message is None
                    or (
                        self.store.queue.platform_epoch(context_message.platform) == chat_epoch
                        and self.batch_authorized(context_message, original_members)
                        and is_persona_owner(context_message, self.s)
                        and all(is_persona_owner(m, self.s) for m in original_members)
                    )
                )
            )

        async def turn_current() -> bool:
            if context_message is not None:
                if await self.recalled(dispatch_sources):
                    return False
                if (
                    reply_epoch is not None
                    and await session_epoch(self.sessions, context_message) != reply_epoch
                ):
                    return False
            return turn_allowed()

        if (
            raw_name in {_LEARN_SONG_ACTION_NAME, _SWITCH_SONG_VERSION_ACTION_NAME}
            and not await turn_current()
        ):
            return
        if raw_name == _LEARN_SONG_ACTION_NAME:
            await self._run_learn_song_owner_action(
                trigger, engine, cfg, context_message=context_message, still_valid=turn_current
            )
            return
        if raw_name == _SWITCH_SONG_VERSION_ACTION_NAME:
            await self._run_switch_song_version_owner_action(
                trigger, cfg, context_message=context_message
            )
            return
        spec = catalog.actions.get(raw_name)
        if spec is None or "owner_chat" not in spec.origins:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip "
                "reason=action_origin_forbidden",
                spec.name if spec is not None else "unknown",
            )
            return
        owner_mod = catalog.owners.get(spec.name, "")
        if not owner_mod or (inactive := catalog.inactive_reason(owner_mod)):
            reason_code = (
                str(inactive)
                if isinstance(inactive, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", inactive)
                else "module_disabled"
            )
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=%s",
                spec.name,
                reason_code,
            )
            return
        if cfg.action_modes.get(spec.name, "active") == "off":
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=action_disabled",
                spec.name,
            )
            return
        if unavail := spec.unavailable():
            reason_code = (
                str(unavail)
                if isinstance(unavail, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", unavail)
                else "action_unavailable"
            )
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=%s",
                spec.name,
                reason_code,
            )
            return
        if not turn_allowed():
            return
        parsed_args: dict[str, Any] = {}
        raw_args_json = trigger.arguments_json
        if isinstance(raw_args_json, str) and raw_args_json.strip():
            try:
                loaded = json.loads(raw_args_json)
            except (ValueError, TypeError):
                log.info(
                    "event=owner_chat_action_done action=%s status=not_dispatched "
                    "reason=invalid_action_arguments",
                    spec.name,
                )
                return
            if not isinstance(loaded, dict):
                log.info(
                    "event=owner_chat_action_done action=%s status=not_dispatched "
                    "reason=invalid_action_arguments",
                    spec.name,
                )
                return
            parsed_args = loaded
        alias = next((a for a in spec.aliases if a[0] == owner_mod), None)
        policy = self._owner_chat_policy(owner_mod, spec.name, parsed_args)

        def current_scope() -> str:
            if (
                policy is not None
                and not policy.requires_delivery
                and context_message is not None
                and context_message.kind == "group"
            ):
                # Only an authenticated inbound command can control its own
                # chat's existing work. It grants no future delivery rights.
                return f"{context_message.platform}:{context_message.conversation_id}"
            return self._resolve_verified_reply_scope(context_message)

        reply_scope = current_scope()
        ticket = {
            "action_name": spec.name,
            "target_module": owner_mod,
            "action_type": alias[1] if alias else spec.name,
            "origin": "owner_chat",
            "target_scope": "",
            "arguments": parsed_args,
        }
        if reply_scope:
            ticket["reply_scope"] = reply_scope
        try:
            resolved_spec, validated = engine.resolve(ticket)
        except ValueError as exc:
            log.info(
                "event=owner_chat_action_done action=%s status=gated_skip reason=%s",
                spec.name,
                reject_reason(exc),
            )
            return
        except Exception as exc:
            log.warning(
                "event=owner_chat_action_done action=%s status=not_dispatched reason=%s",
                spec.name,
                type(exc).__name__,
            )
            return
        modules = getattr(self, "modules", None)
        mod = modules.get(owner_mod) if modules is not None and hasattr(modules, "get") else None
        disable_seq = getattr(mod, "module_disable_seq", 0)

        def action_allowed() -> bool:
            return (
                not catalog.inactive_reason(owner_mod)
                and (mod is None or modules.get(owner_mod) is mod)
                and getattr(mod, "module_disable_seq", 0) == disable_seq
                and engine.config.action_modes.get(resolved_spec.name, "active") != "off"
                and not resolved_spec.unavailable()
                and reply_scope == current_scope()
            )

        def dispatch_allowed() -> bool:
            return turn_allowed() and action_allowed()

        async def still_valid() -> bool:
            # Downloads, staging and the action itself may outlive the chat
            # batch. Check its participants (including any newly selected
            # upload), session and return address at each outbound boundary.
            return await turn_current() and action_allowed()

        async def notify_action(notice: str) -> None:
            # Error notices (including hands_unavailable / module disabled) only
            # depend on the originating chat turn remaining valid, not on the
            # target action plugin still being active.
            if reply_epoch is None or context_message is None or not await turn_current():
                return
            await self.store.enqueue_reply(
                self.store.vault.digest("action-feedback", self.store.event_key(context_message)),
                context_message,
                notice,
                session_epoch=reply_epoch,
                participants=dispatch_sources,
            )

        if not reply_scope and policy is not None:
            # A reply to the current request is allowed even when later
            # proactive delivery to the chat is disabled. Do not stage files.
            await notify_action(
                "当前会话无法接收任务结果，这次操作没有执行。请在私聊中发起，或在管理台确认本群允许主动推送。"
                if context_message is not None and context_message.kind == "group"
                else "当前会话无法接收任务结果，这次操作没有执行。请检查账号绑定和推送设置。"
            )
            return
        if (
            context_message is not None
            and bool(getattr(mod, "accepts_turn_attachments", False))
            and (policy is None or policy.accepts_attachments)
        ):
            try:
                with delivery_guard(dispatch_allowed):
                    staged = await self._stage_owner_turn_attachments(
                        owner_mod, context_message, dispatch_sources, still_valid
                    )
            except Rejected as exc:
                if str(exc) == "plugin_dispatch_revoked":
                    return
                raise
            if staged:
                ticket["staged_attachments"] = staged
        # This task outlives the chat batch. A withdrawal during the last stage
        # RPC must stop the action even if the plugin already accepted the bytes.
        if not await still_valid():
            return
        try:
            call = ActionCall(
                ticket,
                validated,
                engine.clock(),
                still_allowed=dispatch_allowed,
            )
            outcome = await resolved_spec.run(call)
            raw_status = str(getattr(outcome, "status", "done") or "done")
            raw_reason = str(getattr(outcome, "reason", "ok") or "ok")
            status_code = (
                raw_status if re.fullmatch(r"[A-Za-z0-9_.:-]{1,32}", raw_status) else "done"
            )
            reason_code = raw_reason if re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", raw_reason) else "ok"
            log.info(
                "event=owner_chat_action_done action=%s status=%s reason=%s",
                resolved_spec.name,
                status_code,
                reason_code,
            )
            # Do not forward plugin text, task IDs or the previous chat's
            # destination. Use the original turn's revocation and epoch checks.
            notice = (
                _REJECTED_ACTION_NOTICES.get(reason_code) if status_code == "gated_skip" else None
            )
            if owner_mod == "hands" and status_code in {"gated_skip", "not_dispatched"}:
                notice = notice or _HANDS_REJECTION_NOTICES.get(reason_code)
                if status_code == "gated_skip" and not notice:
                    notice = "双手模块没有执行这次操作，请核对请求和模块状态。"
            if (
                owner_mod == "hands"
                and resolved_spec.name == "hands.subscribe_topic"
                and status_code == "done"
                and reason_code == "subscribed"
                and outcome.details.get("queued") is False
            ):
                reason = outcome.details.get("run_reason")
                topic = outcome.details.get("topic")
                previous_run = isinstance(topic, dict) and topic.get("previous_run_active") is True
                if parsed_args.get("run_immediately") is True or reason:
                    if reason in ("previous_run_active", "topic_already_running", "topic_cooldown"):
                        notice = "专题已保存。" + _HANDS_REJECTION_NOTICES[reason]
                    else:
                        notice = "专题已保存，本次即时巡查未入队。请核对专题和双手模块状态。"
                elif previous_run:
                    notice = "专题已保存，旧巡查结果不会按新设置推送。新配置将在下个周期生效。"
            if notice:
                await notify_action(notice)
            if status_code == "done" and resolved_spec.name != "mc.connect":
                planner = getattr(engine, "planner", None)
                replan = getattr(planner, "request_replan", None)
                if callable(replan):
                    try:
                        await replan(delay_seconds=35.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning(
                "event=owner_chat_action_done action=%s status=not_dispatched reason=%s",
                resolved_spec.name,
                type(exc).__name__,
            )
