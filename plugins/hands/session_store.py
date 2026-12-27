"""Three-tier session lifecycle store for the Hermes `hands` plugin.

Session tiers:
1. ``oneshot`` — Ephemeral session created per dispatch and deleted/archived immediately after.
2. ``task``    — Short-lived follow-up ticket (default 24h TTL, bounded active slots with LRU
                 eviction, automatic summary handoff rollover at turn ceiling, optional fork).
3. ``topic``   — Periodic/recurring topic slot backed by a compact workspace state file
                 (`/opt/data/workspace/topics/<topic_key>/state.md`); each run uses a fresh
                 Hermes session and archives it on completion to prevent context bloat.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from hakimi_plugin_sdk.hands_privacy import detect_sensitive_goal
from hakimi_plugin_sdk.hands_results import hands_failure_flags

HandsMode = Literal["task", "oneshot", "topic"]
ModelTier = Literal["fast", "standard", "deep", "max"]
TaskStatus = Literal["running", "idle", "failed"]

DEFAULT_PROVIDER = "google-ai-ultra"
DEFAULT_MODEL_TIERS: dict[ModelTier, str] = {
    "fast": "gemini-3.5-flash-lite",
    "standard": "gemini-4-hydrogen",
    "deep": "gemini-4-neon",
    "max": "gemini-4-carbon",
}

DEFAULT_TASK_TTL_SECONDS = 24 * 3600.0
DEFAULT_MAX_ACTIVE_TASKS = 5
DEFAULT_MAX_TURNS_PER_SESSION = 15
DEFAULT_MAX_RECENT_COMPLETED = 10
DEFAULT_MAX_TOPICS = 20
LEGACY_KV_BYTES = 16 * 1024
HANDS_KV_BYTES = 64 * 1024

WORKSPACE_ROOT = "/opt/data/workspace"

_TOPIC_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}\Z")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}\Z")
_REPLY_SCOPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,20}:-?[A-Za-z0-9_.:-]{1,80}\Z")


def validate_topic_key(raw: str) -> str:
    cleaned = str(raw or "").strip().lower()
    if not _TOPIC_KEY_RE.fullmatch(cleaned):
        raise ValueError("topic_key must match ^[a-z0-9][a-z0-9_-]{1,31}$")
    return cleaned


def validate_task_id(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not _TASK_ID_RE.fullmatch(cleaned):
        raise ValueError("invalid task_id format")
    return cleaned


def sanitize_reply_scope(raw: Any) -> str:
    cleaned = str(raw or "").strip()
    if not cleaned or not _REPLY_SCOPE_RE.fullmatch(cleaned):
        return ""
    return cleaned


def is_group_reply_scope(scope: str) -> bool:
    return bool(scope) and not scope.startswith(("owner:", "boundowner:", "private:"))


def topic_workspace(topic_key: str, reply_scope: str, *, planner_owned: bool = False) -> str:
    """Keep planner and chat topics separate from legacy unscoped state files."""
    if not reply_scope:
        if planner_owned:
            return f"{WORKSPACE_ROOT}/topics/_planner/{topic_key}"
        return f"{WORKSPACE_ROOT}/topics/{topic_key}"
    audience = hashlib.sha256(reply_scope.encode()).hexdigest()[:24]
    return f"{WORKSPACE_ROOT}/topics/{audience}/{topic_key}"


def compact_text(text: str, limit: int) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def history_excerpt(text: str, limit: int) -> str:
    """Check before truncation, even when an older plugin wrote the record."""
    return "[已隐去]" if detect_sensitive_goal(text) else compact_text(text, limit)


def kv_bytes(value: Any) -> int:
    """Match the host's state.set check, including JSON escaping and separator spaces."""
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def trim_kv_text(
    payload: dict[str, Any],
    budget: int,
    *groups: tuple[list[dict[str, Any]], str, int],
) -> bool:
    """Shorten lower-priority text in a snapshot, leaving live records untouched."""
    over = kv_bytes(payload) - budget
    for rows, key, limit in groups:
        for row in reversed(rows):
            if over <= 0:
                return True
            original = row[key]
            if len(original) <= limit:
                continue
            shorter = compact_text(original, limit) if limit else ""
            saved = kv_bytes(original) - kv_bytes(shorter)
            if saved > 0:
                row[key] = shorter
                over -= saved
    return over <= 0


def derive_title(title: str, goal: str, *, topic_key: str = "") -> str:
    if title and title.strip():
        return compact_text(title, 48)
    if topic_key:
        return compact_text(f"专题:{topic_key}", 48)
    return compact_text(goal, 36) or "后台任务"


def build_hands_system_prompt(
    mode: HandsMode,
    *,
    workspace_dir: str,
    topic_state_path: str | None = None,
    outbox_dir: str = "",
    scheduled_radar: bool = False,
) -> str:
    """Build the headless worker system prompt injected into each new Hermes session."""
    lines = [
        "你是 hakimi-surf 世界引擎的无头后台执行代理（双手）。",
        "规则：",
        "1. 不要扮演任何聊天人格，不要向最终用户寒暄，"
        "只面向世界引擎主脑输出干净、客观、结构化的中文执行结果。",
        f"2. 所有中间产物、报告或脚本一律仅保存在指定工作目录：{workspace_dir}。",
        "3. 严禁索取、记录或外泄任何个人隐私记忆、密码、Cookie、API Key 或未公开私人稿件。",
        "4. 回复结构优先包含：【结论摘要】（3-5 句以内）、"
        "【关键细节/出处】（含公开链接，如有）、【产物路径】（如有落盘文件）。",
    ]
    if outbox_dir:
        lines.append(
            f"5. 最终交付产物目录（Outbox）：{outbox_dir}。"
            "若任务要求生成可发送给用户的图片/图表（png/jpg/webp/gif，单张≤5MB）"
            "或文档/报告/表格/压缩包（pdf/md/txt/csv/tsv/json/html/xlsx/docx/pptx/zip，单文件≤10MB，最多4个），"
            "请先创建该目录并将最终成品写入其中（保持常规可读权限，勿设为 600；"
            "仅放最终交付成品，切勿放入临时脚本、隐藏文件、.env 或凭证）。"
        )
        next_idx = 6
    else:
        next_idx = 5

    if mode == "oneshot":
        lines.append(f"{next_idx}. 本会话为一次性即用即焚任务，请一步到位给出完整可复用结论。")
    elif mode == "topic" and topic_state_path:
        topic_rule = (
            f"{next_idx}. 本会话为周期专题轮换任务："
            f"执行前先检查并读取 {topic_state_path}（若存在），"
            "完成后将最新精简状态（已覆盖条目、核心结论、待跟进项，控制在 40 行内）"
            "写回该文件，避免冗余历史堆积。"
        )
        if scheduled_radar:
            topic_rule += (
                "若对照状态文件后确认本轮没有任何实质性新进展或值得推送的新条目，"
                "请勿重复播报旧内容，最终回复必须严格只输出 [NO_UPDATE]（可同行附一句简短原因）。"
            )
        lines.append(topic_rule)
    else:
        lines.append(
            f"{next_idx}. 本会话为可追问短周期工单："
            "若将大段资料落盘到工作目录，请在回复中标注文件路径以便后续追问秒速复用。"
        )
    return "\n".join(lines)


def build_topic_turn_message(
    goal: str,
    state_path: str,
    *,
    prior_summary: str = "",
    scheduled_radar: bool = False,
    outbox_dir: str = "",
) -> str:
    header = [f"[专题状态文件] {state_path}"]
    if outbox_dir:
        header.append(f"[本轮交付产物目录] {outbox_dir}")
    if prior_summary:
        header.append(f"[上轮简报] {history_excerpt(prior_summary, 280)}")
    if scheduled_radar:
        header.append(
            "请先读取上述状态文件（若存在），检索并对比是否有实质性新变化。"
            "若有新进展，将更新后的精简状态写回状态文件并输出本次简报；"
            "若无任何值得推送的新进展，请勿重复旧内容，严格只输出 [NO_UPDATE]。"
        )
    else:
        header.append(
            "请先读取上述状态文件（若存在），完成本次任务后将更新后的精简状态写回该文件，并输出本次简报。"
        )
    header.append("")
    header.append(f"[本次任务]\n{goal}")
    return "\n".join(header)


def build_inbox_attachment_prefix(attachments: Sequence[dict[str, Any]]) -> str:
    """Format verified-Owner inbox attachment paths injected at the top of a Hermes turn."""
    if not attachments:
        return ""
    lines = ["[主人随本轮消息附带的只读输入文件]"]
    for item in attachments:
        path = str(item.get("hermes_path") or "").strip()
        if not path:
            continue
        fname = str(item.get("filename") or "").strip()
        kind = str(item.get("kind") or "file").strip()
        mime = str(item.get("mime_type") or "application/octet-stream").strip()
        size = int(item.get("byte_size") or 0)
        lines.append(f"- {path} (name={fname}, kind={kind}, mime={mime}, bytes={size})")
    if len(lines) <= 1:
        return ""
    lines.append("请直接读取上述输入文件进行分析或处理；切勿在回复或产物中泄露敏感凭证。")
    return "\n".join(lines)


def build_handoff_extract_prompt(workspace_dir: str) -> str:
    handoff_path = f"{workspace_dir}/handoff.md"
    return (
        "本工单轮次已达上限，即将切换到干净的新会话继续工作。"
        "请将目前为止的【任务目标、已完成结论、关键来源链接、"
        f"工作目录 {workspace_dir} 下的重要产物路径、尚未解决的问题】"
        f"精炼写入 {handoff_path}（不超过 50 行），"
        "并在本次回复中输出一段不超过 400 字的交接摘要。"
    )


def build_handoff_resume_message(goal: str, handoff_summary: str, workspace_dir: str) -> str:
    handoff_path = f"{workspace_dir}/handoff.md"
    parts = [
        "[工单上下文已自动交接至新会话]",
        f"交接文件：{handoff_path}（如需要完整细节请先读取该文件）",
    ]
    if handoff_summary:
        parts.append(f"前序进展摘要：{history_excerpt(handoff_summary, 500)}")
    parts.append("")
    parts.append(f"[本轮追问/续办目标]\n{goal}")
    return "\n".join(parts)


@dataclass
class TaskRecord:
    """Active follow-up task ticket mapped to a Hermes session."""

    task_id: str
    title: str
    hermes_session_id: str
    model_tier: ModelTier = "standard"
    model: str = DEFAULT_MODEL_TIERS["standard"]
    turns: int = 0
    status: TaskStatus = "idle"
    created_at: float = 0.0
    last_active_at: float = 0.0
    expires_at: float = 0.0
    last_summary: str = ""
    last_error: str = ""
    workspace_dir: str = ""
    handoff_count: int = 0
    forked_from: str = ""
    reply_scope: str = ""
    scope_verified: bool = True
    planner_owned: bool = False
    not_submitted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "hermes_session_id": self.hermes_session_id,
            "model_tier": self.model_tier,
            "model": self.model,
            "turns": self.turns,
            "status": self.status,
            "created_at": self.created_at,
            "last_active_at": self.last_active_at,
            "expires_at": self.expires_at,
            "last_summary": self.last_summary,
            "last_error": self.last_error,
            "workspace_dir": self.workspace_dir,
            "handoff_count": self.handoff_count,
            "forked_from": self.forked_from,
            "reply_scope": self.reply_scope,
            "scope_verified": self.scope_verified,
            **({"not_submitted": True} if self.not_submitted else {}),
            **({"planner_owned": True} if self.planner_owned else {}),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TaskRecord | None:
        if not isinstance(raw, dict):
            return None
        tid = str(raw.get("task_id") or "").strip()
        sid = str(raw.get("hermes_session_id") or "").strip()
        if not tid or not sid:
            return None
        tier_raw = str(raw.get("model_tier") or "standard")
        tier: ModelTier = tier_raw if tier_raw in DEFAULT_MODEL_TIERS else "standard"  # type: ignore[assignment]
        status_raw = str(raw.get("status") or "idle")
        # Heal orphaned running state left by container crash/restart.
        status: TaskStatus = "failed" if status_raw == "failed" else "idle"
        return cls(
            task_id=tid,
            title=history_excerpt(str(raw.get("title") or tid), 60),
            hermes_session_id=sid,
            model_tier=tier,
            model=str(raw.get("model") or DEFAULT_MODEL_TIERS[tier]),
            turns=max(0, int(raw.get("turns") or 0)),
            status=status,
            created_at=float(raw.get("created_at") or 0.0),
            last_active_at=float(raw.get("last_active_at") or 0.0),
            expires_at=float(raw.get("expires_at") or 0.0),
            last_summary=history_excerpt(str(raw.get("last_summary") or ""), 280),
            last_error=history_excerpt(str(raw.get("last_error") or ""), 120),
            workspace_dir=str(raw.get("workspace_dir") or f"{WORKSPACE_ROOT}/tasks/{tid}"),
            handoff_count=max(0, int(raw.get("handoff_count") or 0)),
            forked_from=str(raw.get("forked_from") or ""),
            reply_scope=sanitize_reply_scope(raw.get("reply_scope")),
            # Old clients could overwrite the destination of a private session.
            scope_verified=raw.get("scope_verified") is True,
            not_submitted=raw.get("not_submitted") is True,
            planner_owned=raw.get("planner_owned") is True and not raw.get("reply_scope"),
        )


@dataclass
class TopicRecord:
    """Rolling topic slot backed by a compact workspace state file."""

    topic_key: str
    title: str
    state_path: str
    run_count: int = 0
    last_run_at: float = 0.0
    last_summary: str = ""
    last_model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_key": self.topic_key,
            "title": self.title,
            "state_path": self.state_path,
            "run_count": self.run_count,
            "last_run_at": self.last_run_at,
            "last_summary": self.last_summary,
            "last_model": self.last_model,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TopicRecord | None:
        if not isinstance(raw, dict):
            return None
        key = str(raw.get("topic_key") or "").strip().lower()
        if not _TOPIC_KEY_RE.fullmatch(key):
            return None
        return cls(
            topic_key=key,
            title=history_excerpt(str(raw.get("title") or f"专题:{key}"), 60),
            state_path=str(raw.get("state_path") or f"{WORKSPACE_ROOT}/topics/{key}/state.md"),
            run_count=max(0, int(raw.get("run_count") or 0)),
            last_run_at=float(raw.get("last_run_at") or 0.0),
            last_summary=history_excerpt(str(raw.get("last_summary") or ""), 280),
            last_model=str(raw.get("last_model") or ""),
        )


@dataclass
class CompletedRecord:
    """Compact audit trail entry for recently completed or failed runs."""

    task_id: str
    title: str
    mode: HandsMode
    ok: bool
    finished_at: float
    summary: str = ""
    error: str = ""
    model: str = ""
    artifact_count: int = 0
    not_submitted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "mode": self.mode,
            "ok": self.ok,
            "finished_at": self.finished_at,
            "summary": self.summary,
            "error": self.error,
            "model": self.model,
            "artifact_count": self.artifact_count,
            **({"not_submitted": True} if self.not_submitted else {}),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CompletedRecord | None:
        if not isinstance(raw, dict):
            return None
        tid = str(raw.get("task_id") or "").strip()
        if not tid:
            return None
        mode_raw = str(raw.get("mode") or "task")
        mode: HandsMode = mode_raw if mode_raw in {"task", "oneshot", "topic"} else "task"  # type: ignore[assignment]
        return cls(
            task_id=tid,
            title=history_excerpt(str(raw.get("title") or tid), 60),
            mode=mode,
            ok=bool(raw.get("ok", True)),
            finished_at=float(raw.get("finished_at") or 0.0),
            summary=history_excerpt(str(raw.get("summary") or ""), 280),
            error=history_excerpt(str(raw.get("error") or ""), 120),
            not_submitted=raw.get("not_submitted") is True,
            model=str(raw.get("model") or ""),
            artifact_count=max(0, int(raw.get("artifact_count") or 0)),
        )


@dataclass
class HandsSessionStore:
    """In-memory + KV-serializable session lifecycle registry."""

    task_ttl_seconds: float = DEFAULT_TASK_TTL_SECONDS
    max_active_tasks: int = DEFAULT_MAX_ACTIVE_TASKS
    max_turns_per_session: int = DEFAULT_MAX_TURNS_PER_SESSION
    max_recent_completed: int = DEFAULT_MAX_RECENT_COMPLETED
    max_topics: int = DEFAULT_MAX_TOPICS
    provider: str = DEFAULT_PROVIDER
    model_tiers: dict[ModelTier, str] = field(default_factory=lambda: dict(DEFAULT_MODEL_TIERS))
    active_tasks: dict[str, TaskRecord] = field(default_factory=dict)
    topics: dict[str, TopicRecord] = field(default_factory=dict)
    recent_completed: list[CompletedRecord] = field(default_factory=list)
    run_seq: int = 0

    def resolve_model(self, tier: ModelTier) -> str:
        return self.model_tiers.get(tier) or DEFAULT_MODEL_TIERS["standard"]

    def next_task_id(self, *, prefix: str = "h") -> str:
        for _ in range(16):
            candidate = f"{prefix}_{uuid.uuid4().hex[:6]}"
            if candidate not in self.active_tasks:
                return candidate
        return f"{prefix}_{uuid.uuid4().hex[:10]}"

    def next_run_seq(self) -> int:
        self.run_seq += 1
        return self.run_seq

    def load_from_dict(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        self.active_tasks.clear()
        for item in raw.get("active_tasks") or []:
            rec = TaskRecord.from_dict(item)
            if rec is not None:
                self.active_tasks[rec.task_id] = rec
        self.topics.clear()
        for item in raw.get("topics") or []:
            trec = TopicRecord.from_dict(item)
            if trec is not None:
                self.topics[trec.topic_key] = trec
        self.recent_completed.clear()
        for item in raw.get("recent_completed") or []:
            crec = CompletedRecord.from_dict(item)
            if crec is not None:
                self.recent_completed.append(crec)
        self.recent_completed = self.recent_completed[: self.max_recent_completed]
        try:
            self.run_seq = max(self.run_seq, int(raw.get("run_seq") or 0))
        except (TypeError, ValueError):
            pass

    def export_dict(self) -> dict[str, Any]:
        # Stay compatible with older hosts whenever the recovery metadata fits.
        # At maximum capacity, identities and routes alone can exceed 16 KiB.
        for budget in (LEGACY_KV_BYTES, HANDS_KV_BYTES):
            if (snapshot := self._snapshot_with_budget(budget)) is not None:
                return snapshot
        raise ValueError("Hands recovery metadata exceeds KV storage budget")

    def _snapshot_with_budget(self, budget: int) -> dict[str, Any] | None:
        tasks = [rec.to_dict() for rec in self.ordered_active_tasks()]
        topics = [rec.to_dict() for rec in self.ordered_topics()]
        history = [rec.to_dict() for rec in self.recent_completed[: self.max_recent_completed]]
        payload = {
            "version": 1,
            "run_seq": self.run_seq,
            "active_tasks": tasks,
            "topics": topics,
            "recent_completed": history,
        }
        # Trim old result excerpts before touching the live handoff summaries.
        if trim_kv_text(
            payload,
            budget,
            (history, "summary", 64),
            (topics, "last_summary", 80),
            (tasks, "last_summary", 80),
        ):
            return payload
        while history and kv_bytes(payload) > budget:
            history.pop()
        if trim_kv_text(payload, budget, (topics, "last_summary", 0), (tasks, "last_summary", 0)):
            return payload
        return None

    def ordered_active_tasks(self) -> list[TaskRecord]:
        return sorted(
            self.active_tasks.values(),
            key=lambda r: (r.status == "running", r.last_active_at, r.created_at),
            reverse=True,
        )

    def ordered_topics(self) -> list[TopicRecord]:
        return sorted(self.topics.values(), key=lambda r: r.last_run_at, reverse=True)

    def register_task(
        self,
        *,
        task_id: str,
        title: str,
        hermes_session_id: str,
        model_tier: ModelTier,
        model: str,
        now: float,
        forked_from: str = "",
        reply_scope: str = "",
        planner_owned: bool = False,
        status: TaskStatus = "running",
    ) -> TaskRecord:
        rec = TaskRecord(
            task_id=task_id,
            title=title,
            hermes_session_id=hermes_session_id,
            model_tier=model_tier,
            model=model,
            turns=0,
            status=status,
            created_at=now,
            last_active_at=now,
            expires_at=now + self.task_ttl_seconds,
            workspace_dir=f"{WORKSPACE_ROOT}/tasks/{task_id}",
            forked_from=forked_from,
            reply_scope=sanitize_reply_scope(reply_scope),
            planner_owned=planner_owned,
        )
        self.active_tasks[task_id] = rec
        return rec

    def touch_task_completed(
        self,
        task_id: str,
        *,
        summary: str,
        now: float,
        model: str = "",
        new_session_id: str | None = None,
        did_handoff: bool = False,
    ) -> TaskRecord | None:
        rec = self.active_tasks.get(task_id)
        if rec is None:
            return None
        if new_session_id:
            rec.hermes_session_id = new_session_id
        if did_handoff:
            rec.handoff_count += 1
            rec.turns = 1
        else:
            rec.turns += 1
        if model:
            rec.model = model
        rec.status = "idle"
        rec.last_error = ""
        rec.not_submitted = False
        rec.last_active_at = now
        rec.expires_at = now + self.task_ttl_seconds
        rec.last_summary = history_excerpt(summary, 280)
        return rec

    def touch_task_failed(
        self, task_id: str, *, error: str, now: float, not_submitted: bool = False
    ) -> TaskRecord | None:
        rec = self.active_tasks.get(task_id)
        if rec is None:
            return None
        rec.status = "failed"
        rec.last_error = history_excerpt(error, 120)
        rec.not_submitted = not_submitted
        rec.last_active_at = now
        rec.expires_at = now + self.task_ttl_seconds
        return rec

    def record_topic_run(
        self,
        *,
        topic_key: str,
        title: str,
        summary: str,
        model: str,
        now: float,
        reply_scope: str = "",
        planner_owned: bool = False,
    ) -> TopicRecord:
        existing = self.topics.get(topic_key)
        state_path = (
            f"{topic_workspace(topic_key, reply_scope, planner_owned=planner_owned)}/state.md"
        )
        if existing is None or existing.state_path != state_path:
            existing = TopicRecord(
                topic_key=topic_key,
                title=title,
                state_path=state_path,
            )
            self.topics[topic_key] = existing
        existing.title = title or existing.title
        existing.run_count += 1
        existing.last_run_at = now
        existing.last_summary = history_excerpt(summary, 280)
        existing.last_model = model
        if len(self.topics) > self.max_topics:
            oldest = sorted(self.topics.values(), key=lambda r: r.last_run_at)[
                : len(self.topics) - self.max_topics
            ]
            for victim in oldest:
                if victim.topic_key != topic_key:
                    self.topics.pop(victim.topic_key, None)
        return existing

    def record_completed(
        self,
        *,
        task_id: str,
        title: str,
        mode: HandsMode,
        ok: bool,
        now: float,
        summary: str = "",
        error: str = "",
        model: str = "",
        artifact_count: int = 0,
        not_submitted: bool = False,
    ) -> None:
        entry = CompletedRecord(
            task_id=task_id,
            title=history_excerpt(title, 60),
            mode=mode,
            ok=ok,
            finished_at=now,
            summary=history_excerpt(summary, 280),
            error=history_excerpt(error, 120),
            model=model,
            artifact_count=max(0, int(artifact_count)),
            not_submitted=not_submitted,
        )
        self.recent_completed.insert(0, entry)
        del self.recent_completed[self.max_recent_completed :]

    def expire_and_prune(self, now: float) -> list[tuple[str, str]]:
        """Remove expired or LRU-overflowed idle tasks; return `(task_id, session_id)` pairs."""
        evicted: list[tuple[str, str]] = []
        for tid, rec in list(self.active_tasks.items()):
            if rec.status != "running" and rec.expires_at > 0 and rec.expires_at <= now:
                evicted.append((tid, rec.hermes_session_id))
                self.active_tasks.pop(tid, None)

        if len(self.active_tasks) > self.max_active_tasks:
            candidates = [rec for rec in self.active_tasks.values() if rec.status != "running"]
            candidates.sort(key=lambda r: (r.last_active_at, r.created_at))
            overflow = len(self.active_tasks) - self.max_active_tasks
            for victim in candidates[:overflow]:
                evicted.append((victim.task_id, victim.hermes_session_id))
                self.active_tasks.pop(victim.task_id, None)
        return evicted

    def remove_task(self, task_id: str) -> TaskRecord | None:
        return self.active_tasks.pop(task_id, None)

    def needs_handoff(self, task_id: str) -> bool:
        rec = self.active_tasks.get(task_id)
        return rec is not None and rec.turns >= self.max_turns_per_session

    def running_count(self) -> int:
        return sum(1 for rec in self.active_tasks.values() if rec.status == "running")

    def sensor_summary(
        self, *, hermes_online: bool, inflight_total: int = 0, radar_count: int = 0
    ) -> str:
        state_str = "在线" if hermes_online else "离线"
        running = max(self.running_count(), inflight_total)
        radar_part = f" · 雷达订阅 {radar_count}" if radar_count > 0 else ""
        return (
            f"Hermes 双手{state_str}（执行中 {running} · "
            f"活跃工单 {len(self.active_tasks)}/{self.max_active_tasks}"
            f" · 专题 {len(self.topics)}{radar_part}）"
        )

    def planning_fingerprint(self, *, hermes_online: bool, inflight_total: int = 0) -> str:
        latest_done = self.recent_completed[0].finished_at if self.recent_completed else 0.0
        return (
            f"on={int(hermes_online)},run={max(self.running_count(), inflight_total)},"
            f"act={len(self.active_tasks)},seq={self.run_seq},done={int(latest_done)}"
        )

    def active_context_payload(self, *, now: float | None = None, limit: int = 5) -> dict[str, Any]:
        """Compact task history for verified Owner private chat."""
        cap = max(1, min(int(limit), self.max_active_tasks))
        cur = time.time() if now is None else float(now)
        tasks_out: list[dict[str, Any]] = []
        for rec in self.ordered_active_tasks()[:cap]:
            if rec.status != "running" and rec.expires_at > 0 and rec.expires_at <= cur:
                continue
            item: dict[str, Any] = {
                "id": rec.task_id,
                "title": compact_text(rec.title, 28),
                "status": rec.status,
                "turns": rec.turns,
                "tier": rec.model_tier,
            }
            if rec.status == "failed":
                flags = hands_failure_flags(rec.last_error, not_submitted=rec.not_submitted)
                if flags.get("result_unconfirmed"):
                    item["status"] = "unconfirmed"
                elif rec.not_submitted:
                    item["not_submitted"] = True
            elif rec.last_summary:
                item["summary"] = compact_text(rec.last_summary, 56)
            tasks_out.append(item)

        recent_out: list[dict[str, Any]] = []
        for crec in self.recent_completed[:2]:
            entry: dict[str, Any] = {
                "id": crec.task_id,
                "title": compact_text(crec.title, 28),
                "ok": crec.ok,
            }
            if not crec.ok:
                entry.update(hands_failure_flags(crec.error, not_submitted=crec.not_submitted))
            if crec.ok and crec.summary:
                entry["summary"] = compact_text(crec.summary, 64)
            elif crec.error:
                entry["error"] = compact_text(crec.error, 48)
            recent_out.append(entry)

        payload: dict[str, Any] = {}
        if tasks_out:
            payload["active_hands_tasks"] = tasks_out
        if recent_out:
            payload["recent_hands_results"] = recent_out
        if self.topics:
            payload["hands_topics"] = [t.topic_key for t in self.ordered_topics()[:6]]
        return payload
