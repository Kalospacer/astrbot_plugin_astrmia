"""运行时协调器：主脑、信箱分流、话题概括、read_channel、心跳与钩子。"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import time
import weakref
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .active_gate import ActiveAttentionGate, is_active_gate_configured
from astrbot.api.event import MessageChain
from astrbot.core.agent.message import TextPart, dump_messages
from astrbot.core.agent.runtime import AgentPermissions
from astrbot.core.agent_input import matches_provider_wake_prefix, prepare_agent_input
from astrbot.core.astr_agent_runtime.main_agent.builder import build_main_agent
from astrbot.core.astr_agent_runtime.main_agent.config import MainAgentBuildConfig
from astrbot.core.astr_agent_runtime.main_agent.request import collect_initial_request
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.star.star_tools import StarTools

from .alarms import MiaAlarms
from .config import (
    DEFAULT_HEARTBEAT_PROMPT,
    STANDALONE_HEARTBEAT_PROMPT,
    IrmiaConfig,
    is_in_quiet_window,
    load_irmia_config,
)
from .cron_bridge import is_cron_event
from .heartbeat import HeartbeatEngine, HeartbeatFiring
from .inbox import GroupBatcher, evaluate_channel_message
from .mention import build_mention_notice
from .read_channel_tool import (
    ReadChannelTool,
    execute_read_channel,
    read_channel_description,
)
from .read_image_tool import READ_IMAGE_DESCRIPTION, ReadImageTool, execute_read_image
from .render import (
    SELF_BRIEF_HEADER,
    build_self_brief,
    format_clock_line,
    format_short_time,
    render_heartbeat_prompt,
    render_session_list,
    resolve_tz,
)
from .store import IrmiaStore, is_group_umo, parse_umo
from .topic import TopicSummarizer
from .vision import VisionStore
from .vision_describe import Captioner
from .vision_keep import keep_event_images
from .wake_summary import build_wake_material, summarize_wake

PLUGIN_NAME = "astrbot_plugin_astrmia"
SEND_OK_PREFIX = "Message sent to session"

# 内部日志前缀：心跳小结、定时任务总结、后台任务总结只该进对话历史与日志，
# 绝不能当作聊天消息外发。心跳轮里模型读到历史中的这些条目后照抄群发过一次，
# 因此在 Context.send_message 上加内容级闸门做兜底。
INTERNAL_LOG_PREFIXES = (
    "[IRMIA Wake]",
    "[管家任务通知]",
    "[CronJob]",
    "[BackgroundTask]",
)


def is_internal_log_text(text: str) -> bool:
    """判断文本是否以内部日志前缀开头。"""
    return bool(text) and text.strip().startswith(INTERNAL_LOG_PREFIXES)


# AstrBot 本地运行时在工具提示后追加的工作目录说明；路径随源会话变化，挪到用户消息尾部以稳定 system 前缀
WORKSPACE_NOTE_RE = re.compile(
    r"\nCurrent workspace: `[^`]*`\. .*?do not assume this behavior for other tools\.\n",
    re.S,
)


def _parse_conv_history(conv: Any) -> list[Any]:
    """反序列化 Conversation.history，兼容字符串与列表。"""
    raw_hist = getattr(conv, "history", "[]")
    if isinstance(raw_hist, list):
        return list(raw_hist)
    if isinstance(raw_hist, str) and raw_hist.strip():
        try:
            parsed = json.loads(raw_hist)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


class HeartbeatWakeEvent(AgentWakeupEvent):
    """心跳与手动静默唤醒用的事件：send 全部丢弃，只有工具能对外说话。"""

    async def send(self, message: Any) -> None:
        """丢弃正文。心跳自言自语不该发到窗口。"""
        return

    async def send_streaming(self, generator: Any, use_fallback: bool = False) -> None:
        """静默消费流式生成器。"""
        try:
            async for _ in generator:
                pass
        except Exception:
            pass


def is_internal_silent_event(event: Any) -> bool:
    """无外部事件时不运行聊天钩子。"""
    return event is None


def _collect_event_image_urls(event: Any) -> list[str]:
    """收集单条事件消息链与 image_urls 属性里出现的全部图片地址（去重）。"""
    urls: list[str] = []
    msg_obj = getattr(event, "message_obj", None)
    for comp in getattr(msg_obj, "message", None) or []:
        if comp.__class__.__name__ == "Image":
            u = (
                getattr(comp, "url", None)
                or getattr(comp, "file", None)
                or getattr(comp, "path", None)
            )
            if u and str(u) not in urls:
                urls.append(str(u))
    if isinstance(getattr(event, "image_urls", None), list):
        for u in event.image_urls:
            if u and str(u) not in urls:
                urls.append(str(u))
    return urls


def extract_event_text_and_at(
    event: Any, quote_preview_chars: int = 40
) -> tuple[str, bool, str]:
    """从事件里取出带 [@qq] 的文本、是否 @ 了 Bot、以及 Bot 自身 ID。"""
    self_id = ""
    try:
        self_id = str(event.get_self_id() or "").strip()
    except Exception:
        pass

    is_at_bot = bool(getattr(event, "is_at_or_wake_command", False))
    parts: list[str] = []
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None) or []

    for comp in chain:
        comp_cls = comp.__class__.__name__
        if comp_cls == "At":
            qq = str(getattr(comp, "qq", "") or "").strip()
            if qq:
                parts.append(f"[@{qq}]")
                if self_id and qq == self_id:
                    is_at_bot = True
        elif comp_cls == "AtAll":
            parts.append("[@all]")
        elif comp_cls == "Reply":
            reply_sender = str(getattr(comp, "sender_id", "") or "").strip()
            if self_id and reply_sender == self_id:
                is_at_bot = True
            reply_text = str(getattr(comp, "message_str", "") or "").strip()
            if reply_text:
                parts.append(f"[引用: {reply_text[:quote_preview_chars]}]")
        elif comp_cls == "Plain":
            txt = str(getattr(comp, "text", "") or "")
            if txt:
                parts.append(txt)
        elif comp_cls == "Image":
            parts.append("[图片]")
        elif comp_cls == "Record":
            parts.append("[语音]")
        elif comp_cls == "Video":
            parts.append("[视频]")
        elif comp_cls == "File":
            parts.append("[文件]")

    joined = " ".join(p.strip() for p in parts if p.strip()).strip()
    if not joined:
        joined = str(getattr(event, "message_str", "") or "").strip()
    return joined, is_at_bot, self_id


class _SendMessagePatchProxy:
    """挂在 context.send_message 上的轻量代理，弱引用 runtime 避免形成强引用环。"""

    __slots__ = ("_runtime_ref", "_original")

    def __init__(self, runtime: IrmiaRuntime, original: Any) -> None:
        self._runtime_ref = weakref.ref(runtime)
        self._original = original

    async def __call__(self, session: Any, message_chain: Any) -> Any:
        runtime = self._runtime_ref()
        if runtime is None:
            return await self._original(session, message_chain)
        return await runtime._handle_send_message(
            session, message_chain, self._original
        )


class IrmiaRuntime:
    """协调全局主脑、信箱分流、话题概括、read_channel 工具与呼吸心跳。"""

    def __init__(
        self,
        context: Any,
        config: dict[str, Any] | None,
        logger: Any,
        data_dir: Path | None = None,
    ) -> None:
        self.context = context
        self._raw_config = config if config is not None else {}
        self.logger = logger

        resolved_dir = Path(data_dir) if data_dir is not None else Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.store = IrmiaStore(resolved_dir)
        self.alarms = MiaAlarms(self.store, context, self.tz_name)
        self.batcher = GroupBatcher()
        self.topic_summarizer = TopicSummarizer(self.store, context, logger)
        self.vision_store = VisionStore(
            self.store.data_dir / "vision.db", self.store.data_dir / "kept_images"
        )
        self.captioner = Captioner(
            self.vision_store, context, self.cfg, self._spawn_bg, logger
        )
        self.topic_summarizer.captioner = self.captioner

        cfg = load_irmia_config(self._raw_config)
        self.heartbeat = HeartbeatEngine(
            floor_ms=cfg.heartbeat_floor_min * 60_000,
            ceil_ms=cfg.heartbeat_ceil_min * 60_000,
            tick_ms=cfg.heartbeat_tick_sec * 1000,
            target_mean_ms=cfg.heartbeat_target_mean_min * 60_000,
        )

        self._bot_self_ids: set[str] = set()
        self._auto_master_umo: str | None = None
        # 主脑锁：聊天从读历史持有到任务结束；唤醒思考不持锁，仅小结重读与写回时排队
        self._brain_lock = asyncio.Lock()
        self._brain_owner: asyncio.Task[Any] | None = None
        self._wake_running = False
        self._last_active_event: Any = None
        self._current_chat_event: contextvars.ContextVar[Any] = (
            contextvars.ContextVar("irmia_current_chat_event", default=None)
        )
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._tools_registered = False
        self._read_channel_tool: ReadChannelTool | None = None
        self._read_image_tool: ReadImageTool | None = None
        self._tool_desc_sig: tuple[bool, int, int] | None = None
        # 夜间静默窗口状态：记住上一拍是否在窗口内，用来在出窗口时把心率计时归零
        self._was_in_quiet = False
        # 留底和描述缓存每小时清理一次，不依赖心跳唤醒开关。
        self._vision_cleanup_at = 0.0
        self.active_gate = ActiveAttentionGate(logger)
        self._install_send_message_patch()

    def cfg(self) -> IrmiaConfig:
        """动态读取当前最新配置并按需同步心跳参数与工具描述。"""
        c = load_irmia_config(self._raw_config)
        self.heartbeat.reconfigure(
            floor_min=c.heartbeat_floor_min,
            ceil_min=c.heartbeat_ceil_min,
            target_mean_min=c.heartbeat_target_mean_min,
            tick_sec=c.heartbeat_tick_sec,
        )
        self._sync_tool_descriptions(c)
        return c

    def _active_astrhe(self):
        lookup = getattr(self.context, "get_registered_star", None)
        star = lookup("astrbot_plugin_astrhe") if lookup else None
        if star is not None and star.activated and star.star_cls is not None:
            return star.star_cls.runtime
        return None

    def tz_name(self) -> str:
        """读取 AstrBot 配置的时区，缺省为 Asia/Shanghai。"""
        try:
            tz = str(self.context.get_config().get("timezone") or "").strip()
            return tz or "Asia/Shanghai"
        except Exception:
            return "Asia/Shanghai"

    def admin_ids(self) -> set[str]:
        """读取 AstrBot 配置的管理员 ID 集合。"""
        try:
            raw = self.context.get_config().get("admins_id", []) or []
            return {str(x).strip() for x in raw if str(x).strip()}
        except Exception:
            return set()

    # 生命周期

    async def initialize(self) -> None:
        """启动存储、注册工具、清理过期识图缓存并开启呼吸心跳循环。"""
        self._install_send_message_patch()
        await self.store.open()
        self.alarms.restore_interrupted()
        self._auto_master_umo = (
            await self.store.get_kv("auto_master_umo", "")
        ).strip()
        await asyncio.to_thread(self.vision_store.open)
        await self._maybe_cleanup_vision(self.cfg())
        self._register_tools()
        self._start_heartbeat_loop()
        dist = self.heartbeat.distribution()
        self.logger.info(
            f"[IRMIA] 已启动：心跳区间 {dist.floor_ms / 60000:.0f}~{dist.ceil_ms / 60000:.0f}m, "
            f"目标均值 {dist.mean_ms / 60000:.2f}m (alpha={dist.alpha:.4f})"
        )

    async def terminate(self) -> None:
        """停止心跳循环、等待后台任务收尾并关闭存储。"""
        self._uninstall_send_message_patch()
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None

        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        await self.active_gate.close()
        await asyncio.to_thread(self.vision_store.close)
        await self.store.close()

    def _spawn_bg(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _sync_tool_descriptions(self, cfg: IrmiaConfig) -> None:
        """按最新配置原地刷新已注册工具的描述文本，相关配置未变时跳过。"""
        if self._read_channel_tool is None and self._read_image_tool is None:
            return
        sig = (cfg.topic_summary_enabled, cfg.segment_msg_count, cfg.image_keep_days)
        if sig == self._tool_desc_sig:
            return
        if self._read_channel_tool is not None:
            self._read_channel_tool.description = read_channel_description(
                cfg.topic_summary_enabled,
                segment_msg_count=cfg.segment_msg_count,
            )
        if self._read_image_tool is not None:
            self._read_image_tool.description = READ_IMAGE_DESCRIPTION.format(
                keep_days=cfg.image_keep_days
            )
        self._tool_desc_sig = sig

    def _register_tools(self) -> None:
        if self._tools_registered:
            return
        add_llm_tools = getattr(self.context, "add_llm_tools", None)
        if not callable(add_llm_tools):
            return
        try:
            cfg = self.cfg()
            read_channel_tool = ReadChannelTool(
                handler_fn=self._handle_read_channel_tool,
            )
            # 群聊消息里的图片用 read_image 看。
            read_image_tool = ReadImageTool(
                handler_fn=self._handle_read_image_tool,
            )
            self._read_channel_tool = read_channel_tool
            self._read_image_tool = read_image_tool
            self._sync_tool_descriptions(cfg)
            add_llm_tools(read_channel_tool, read_image_tool)
            self._tools_registered = True
        except Exception as exc:
            self._read_channel_tool = None
            self._read_image_tool = None
            self.logger.warning(f"[IRMIA] 注册工具失败: {exc}")

    async def _handle_read_image_tool(
        self, run_context: Any, **kwargs: Any
    ) -> str:
        """按会话与聊天行编号看图，不接收临时图片路径。"""
        cfg = self.cfg()
        return await execute_read_image(
            store=self.store,
            vstore=self.vision_store,
            captioner=self.captioner,
            sid=str(kwargs.get("sid") or "").strip(),
            msg_id=int(kwargs["msg_id"]),
            index=int(kwargs.get("index", 1)),
            question=str(kwargs.get("question") or "").strip(),
            offset=max(0, int(kwargs.get("offset", 0) or 0)),
            keep_days=cfg.image_keep_days,
        )

    async def _handle_read_channel_tool(
        self, run_context: Any, **kwargs: Any
    ) -> str:
        """read_channel 回调：从事件读单轮状态，防跨会话串扰。"""
        cfg = self.cfg()
        sid = str(kwargs.get("sid") or "").strip()
        before_raw = kwargs.get("before")
        limit_raw = kwargs.get("limit")
        segment_raw = kwargs.get("segment")
        before = int(before_raw) if before_raw is not None else None
        limit = int(limit_raw) if limit_raw is not None else None
        segment = int(segment_raw) if segment_raw is not None else None

        ev = getattr(getattr(run_context, "context", None), "event", None) or self._last_active_event
        called_sid = None
        repeat_reads = None
        if ev is not None and hasattr(ev, "get_extra"):
            called_sid = ev.get_extra("irmia_called_sid")
            repeat_reads = ev.get_extra("irmia_repeat_reads")

        return await execute_read_channel(
            store=self.store,
            sid=sid,
            before=before,
            limit=limit,
            segment=segment,
            segment_page=cfg.segment_rows_per_page,
            summary_enabled=cfg.topic_summary_enabled,
            contacts_map=cfg.contacts_map,
            mention_keywords=cfg.mention_keywords,
            bot_self_ids=self._bot_self_ids,
            called_sid_this_turn=called_sid,
            tz_name=self.tz_name(),
            repeat_counter=repeat_reads,
            captioner=self.captioner if cfg.read_channel_image_enabled else None,
            caption_wait_sec=cfg.read_channel_image_wait_sec,
            caption_max_new=cfg.read_channel_image_max,
            image_brief_max_chars=cfg.image_brief_max_chars,
            msg_max_chars=cfg.msg_max_chars,
            attention_window=cfg.attention_window,
            segment_msg_count=cfg.segment_msg_count,
        )

    async def _record_bot_speech(
        self, umo: str, text: str, cfg: IrmiaConfig | None = None
    ) -> None:
        """统一记录 Bot 自身发出的消息到兜底账本，群聊发言同时激活活跃注意力窗口。"""
        if not umo or not text:
            return
        pid, mtype, sid = parse_umo(umo)
        if not pid or not mtype or not sid:
            return
        now_ts = time.time()
        if is_group_umo(umo):
            eff_cfg = cfg if cfg is not None else self.cfg()
            self.active_gate.mark_bot_spoke(
                umo, text, now_ts, eff_cfg.active_window_sec
            )

        self_id = next(iter(self._bot_self_ids), "bot")
        await self.store.ensure_message_recorded(
            umo=umo,
            platform_id=pid,
            message_type=mtype,
            session_id=sid,
            sender_id=self_id,
            text=text,
            ts=now_ts,
            is_bot=True,
        )

    # 主脑会话绑定

    async def resolve_master_umo(self, cfg: IrmiaConfig | None = None) -> str:
        """取全局主脑 UMO：先配置，再内存缓存。"""
        eff_cfg = cfg if cfg is not None else self.cfg()
        if eff_cfg.master_umo:
            return eff_cfg.master_umo
        if self._auto_master_umo is None:
            self._auto_master_umo = (
                await self.store.get_kv("auto_master_umo", "")
            ).strip()
        return self._auto_master_umo

    async def maybe_bind_master_umo(self, event: Any) -> None:
        """管理员首次私聊时自动绑定主脑会话。"""
        if await self.resolve_master_umo():
            return
        try:
            if not event.is_private_chat():
                return
            sender_id = str(event.get_sender_id() or "").strip()
            is_admin = (
                getattr(event, "role", "") == "admin"
                or sender_id in self.admin_ids()
            )
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            if is_admin and umo:
                self._auto_master_umo = umo
                await self.store.set_kv("auto_master_umo", umo)
                self.logger.info(f"[IRMIA] 已自动绑定全局主脑会话: {umo}")
        except Exception:
            pass

    async def _acquire_brain(self) -> bool:
        """让当前任务取得主脑锁；当前任务已持有时直接复用，返回是否为本次新取得。"""
        task = asyncio.current_task()
        if self._brain_owner is task:
            return False
        await self._brain_lock.acquire()
        self._brain_owner = task
        return True

    def _release_brain(self) -> None:
        self._brain_owner = None
        self._brain_lock.release()

    # 钩子 1：入站分流与攒批

    async def on_incoming_event(self, event: Any) -> None:
        """入站事件：记账、放行指令、私聊直通、群聊进信箱或攒批。"""
        if is_internal_silent_event(event):
            return
        cfg = self.cfg()
        if not cfg.enabled:
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo or umo.startswith(("cron:", "irmia:")):
            return

        pid, mtype, session_id = parse_umo(umo)
        if not pid or not mtype:
            return

        if isinstance(event, AgentWakeupEvent):
            return
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if pid and event.get_platform_name() == "aiocqhttp" and isinstance(raw, dict):
            if raw.get("post_type") == "notice":
                if raw.get("notice_type") in {"group_recall", "friend_recall"} and raw.get("message_id"):
                    await self.store.recall_message(umo, str(raw["message_id"]))
                return

        text, is_platform_at, self_id = extract_event_text_and_at(
            event, cfg.quote_preview_chars
        )
        if self_id:
            self._bot_self_ids.add(self_id)
            msg_obj_at = getattr(event, "message_obj", None)
            for comp in getattr(msg_obj_at, "message", None) or []:
                if comp.__class__.__name__ == "At":
                    comp_qq = str(getattr(comp, "qq", "") or "").strip()
                    comp_name = str(getattr(comp, "name", "") or "").strip().lstrip("@")
                    if comp_qq == self_id and comp_name:
                        self._bot_self_ids.add(comp_name)

        sender_id = ""
        sender_name = ""
        sender_card = ""
        group_name = ""
        try:
            sender_id = str(event.get_sender_id() or "").strip()
            sender_name = str(event.get_sender_name() or "").strip()
            msg_obj = getattr(event, "message_obj", None)
            sender_obj = getattr(msg_obj, "sender", None)
            sender_card = str(
                getattr(sender_obj, "card", "")
                or getattr(sender_obj, "title", "")
                or ""
            ).strip()
            group_obj = getattr(msg_obj, "group", None)
            group_name = str(getattr(group_obj, "group_name", "") or "").strip()
            msg_id = str(getattr(msg_obj, "message_id", "") or "").strip()
        except Exception:
            msg_id = ""

        if self_id and sender_id == self_id:
            return

        is_private = False
        try:
            is_private = bool(event.is_private_chat())
        except Exception:
            is_private = "friend" in mtype.lower() or "c2c" in mtype.lower()

        now_ts = time.time()
        await self.store.ensure_message_recorded(
            umo=umo,
            platform_id=pid,
            message_type=mtype,
            session_id=session_id,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_card=sender_card,
            text=text,
            ts=now_ts,
            platform_message_id=msg_id or None,
            is_bot=False,
            group_name=group_name,
        )

        raw_str = str(getattr(event, "message_str", "") or "").strip()
        is_command = bool(event.get_extra("handlers_parsed_params"))
        decision = evaluate_channel_message(
            is_private=is_private,
            is_platform_at=is_platform_at,
            text=raw_str or text,
            mention_keywords=cfg.mention_keywords,
        )
        if decision.should_wake and not decision.is_private and not is_command:
            self.active_gate.note_explicit_wake(umo, sender_id, now_ts)
        batch_task: asyncio.Task[bool] | None = None
        if not is_command and decision.should_wake and cfg.group_batch_window_sec > 0:
            item = (
                {"text": raw_str or text, "images": _collect_event_image_urls(event)}
                if decision.is_private
                else None
            )
            batch_task = self._spawn_bg(
                self.batcher.wait_my_turn(umo, cfg.group_batch_window_sec, item=item)
            )

        if cfg.image_keep_days > 0 and msg_id:
            await keep_event_images(event, umo, msg_id, self.vision_store, self.logger)
        if is_command:
            return

        if decision.is_private:
            self.heartbeat.note_activity()
            await self.maybe_bind_master_umo(event)

            if batch_task is not None:
                is_leader = await batch_task
                if not is_leader:
                    event.stop_event()
                    return
                batched = self.batcher.pop_batched_items(umo)
                if len(batched) > 1:
                    texts = [str(b.get("text") or "") for b in batched if b]
                    texts = [t for t in texts if t.strip()]
                    event.set_extra("irmia_batched_private_texts", texts)
                    images: list[str] = []
                    for b in batched:
                        for u in (b.get("images") if b else None) or []:
                            if u and str(u) not in images:
                                images.append(str(u))
                    event.set_extra("irmia_batched_private_images", images)

            await self.store.mark_session_all_read(umo)
            if cfg.intercept_direct_reply:
                event.set_extra("enable_streaming", False)
            return

        # 群聊未点名 -> 先 O(1) 检查活跃窗口再进门卫，未放行则拦截进信箱，按条件后台概括话题
        followup_pmids: list[str] | None = None
        caller_name = ""
        if not decision.should_wake:
            if is_active_gate_configured(cfg) and self.active_gate.is_active(
                umo, now_ts, cfg.active_max_consecutive
            ):
                caller_name = self.store.resolve_person_name(
                    sender_id, sender_name, sender_card, cfg.contacts_map
                )
                followup_pmids = await self._pass_active_gate(
                    umo,
                    cfg,
                    {
                        "pmid": msg_id,
                        "sender_id": sender_id,
                        "sender_name": caller_name,
                        "text": text or "[非文本消息]",
                    },
                    group_name,
                )
            if followup_pmids is None:
                event.stop_event()
                if cfg.topic_summary_enabled:
                    self._spawn_bg(
                        self.topic_summarizer.maybe_summarize(
                            umo, cfg, force_for_mention=False
                        )
                    )
                return

        # 群聊已点名 -> 归零心跳计时，执行防大喘气攒批等待
        self.heartbeat.note_activity()
        if batch_task is not None:
            is_leader = await batch_task
            if not is_leader:
                event.stop_event()
                return

        event.is_wake = True
        event.is_at_or_wake_command = True
        event.set_extra("enable_streaming", False)

        st = await self.store.get_session_state(umo)

        # 不在这里等话题概括：先保存上一次缓存的话题，概括扔后台跑，跑完给下次用。
        # 通知卡等聊天回合取得主脑锁后再生成。排队期间已读水位会变。
        cached_topic = ""
        if cfg.topic_summary_enabled:
            cached_topic = str(st.get("topic", "") or "")
            self._spawn_bg(
                self.topic_summarizer.maybe_summarize(umo, cfg, force_for_mention=True)
            )

        where_name = self.store.resolve_session_name(
            umo,
            group_name or str(st.get("group_name", "") or ""),
            sender_id,
            sender_name,
            cfg.contacts_map,
        )
        if not caller_name:
            caller_name = self.store.resolve_person_name(
                sender_id, sender_name, sender_card, cfg.contacts_map
            )
        at_label = format_short_time(
            now_ts, self.tz_name(), always_hm_only=True
        )
        trigger_kind = (
            "followup"
            if followup_pmids is not None
            else ("at" if decision.is_platform_at else "keyword")
        )
        trigger_pmids = (
            followup_pmids
            if followup_pmids is not None
            else ([msg_id] if msg_id else [])
        )

        event.set_extra(
            "irmia_mention_meta",
            {
                "where_name": where_name,
                "caller_name": caller_name,
                "trigger_kind": trigger_kind,
                "at_label": at_label,
                "topic": cached_topic,
                "trigger_pmids": trigger_pmids,
            },
        )
        # 内嵌通知会替她读过这个群；只有不内嵌时，工具才需要按「本轮叫醒群」兜底展示最近消息
        if not cfg.mention_inline_enabled:
            event.set_extra("irmia_called_sid", umo)

    async def _pass_active_gate(
        self, umo: str, cfg: IrmiaConfig, item: dict[str, Any], group_name: str
    ) -> list[str] | None:
        """活跃期内未点名的群消息：防抖攒批后交给判定协议。

        Returns:
            放行时返回本批平台消息编号（可能为空列表），不放行或不是领头者返回 None。
        """
        gate = self.active_gate
        collected = await gate.collect_batch(umo, item, cfg.active_debounce_sec)
        if collected is None:
            return None
        batch, opened_at = collected
        if not gate.may_auto_wake(umo, opened_at, time.time(), cfg.active_max_consecutive):
            return None

        evidence = await gate.build_evidence(
            umo=umo,
            batch=batch,
            store=self.store,
            vision_store=self.vision_store,
            captioner=self.captioner,
            cfg=cfg,
            group_name=group_name,
        )
        result = await gate.decide(
            evidence,
            cfg,
            provider_resolver=lambda: self._resolve_active_provider(cfg.active_provider_id),
        )
        if not result.triggered or not gate.commit_auto_wake(
            umo, opened_at, time.time(), cfg.active_max_consecutive
        ):
            return None
        return [str(it["pmid"]) for it in batch if it.get("pmid")]

    async def _resolve_active_provider(self, provider_id: str) -> Any:
        """仅按显式配置的 active_options.provider_id 取判定模型，不回退话题模型或主模型。"""
        pid = (provider_id or "").strip()
        if not pid:
            return None
        getter = getattr(self.context, "get_provider_by_id", None)
        return getter(pid) if callable(getter) else None

    # 钩子 2：等待 LLM 请求

    async def on_waiting_llm_request(self, event: Any) -> None:
        """聊天在读历史前取主脑锁，持有到保存结束；唤醒只在小结写回时排队。"""
        if is_internal_silent_event(event) or not self.cfg().enabled:
            return
        self._current_chat_event.set(event)
        task = asyncio.current_task()
        if task is not None:
            task.add_done_callback(
                lambda _t, ev=event: self._spawn_bg(
                    self._flush_unconsumed_buffered_chain(ev)
                )
            )
        if event.get_extra("irmia_wake") or event.get_extra("irmia_own_alarm") or event.get_extra("irmia_native_cron"):
            return
        if is_cron_event(event):
            if await self._run_owned_alarm(event) or await self._run_unbound_cron(event):
                event.stop_event()
            return
        master_umo = await self.resolve_master_umo()
        if not master_umo:
            return
        if await self._acquire_brain():
            task.add_done_callback(lambda _t: self._release_brain())
        if event.unified_msg_origin == master_umo or event.get_extra("irmia_chat_writer"):
            return

        # 原生会话仍以消息来源准入并交付；显式不绑定来源历史，避免生成错误的 writer。
        core = MainAgentBuildConfig.from_config(self.context.get_config(umo=event.unified_msg_origin))
        explicit = event.get_extra("provider_request")
        if explicit is None and not matches_provider_wake_prefix(event, core.provider_wake_prefix):
            return
        if explicit is not None and explicit.conversation is None:
            return
        request, _ = await collect_initial_request(event, self.context, core)
        if request is None:
            return
        master = await self._master_conversation(master_umo)
        manager = self.context.conversation_manager
        writer = await manager.create_event_writer(
            master.cid, unified_msg_origin=master_umo, expected_revision=master.revision,
        )
        request.conversation = None
        request.contexts = _parse_conv_history(master)
        event.set_extra("provider_request", request)
        event.set_extra("irmia_chat_writer", writer)

    async def on_agent_done(self, event: Any, run_context: Any, response: Any) -> None:
        """写回本轮共享历史；原会话只负责收消息和交付回复。"""
        writer = event.get_extra("irmia_chat_writer")
        if (
            writer is None or event.is_stopped()
            or getattr(response, "role", None) != "assistant"
            or getattr(run_context, "run_end_reason", None) != "completed"
        ):
            return
        event.set_extra("irmia_chat_writer", None)
        messages = [m for m in run_context.messages if not m._no_save]
        if messages and messages[0].role == "system":
            messages = messages[1:]
        await writer.start_turn({"kind": "astrmia_shared_chat", "umo": event.unified_msg_origin})
        try:
            await writer.save_history(dump_messages(messages), origin=PLUGIN_NAME)
        except Exception:
            event.stop_event()
            await writer.finish_turn("failed")
            raise
        await writer.finish_turn("completed")

    # 钩子 3：LLM 请求前

    async def on_llm_request(self, event: Any, req: Any) -> None:
        """请求前绑定主脑历史、替换点名通知、注入此刻层清单。"""
        if is_internal_silent_event(event):
            return
        cfg = self.cfg()
        if not cfg.enabled:
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if hasattr(event, "set_extra"):
            event.set_extra("irmia_repeat_reads", {})
            event.set_extra("irmia_final_llm_resp", False)
            event.set_extra("irmia_in_decorating", False)
        is_wake = bool(event.get_extra("irmia_wake")) if hasattr(event, "get_extra") else False
        is_cron = is_cron_event(event)
        is_autonomous = is_wake or is_cron
        if not is_autonomous:
            self._last_active_event = event
        self._current_chat_event.set(event)
        if not is_autonomous and isinstance(event, AgentWakeupEvent) and event.source == "plugin":
            # AstrHe 普通入口跳过程序化回合，这里仅补 SDK 聊天请求。
            astrhe = self._active_astrhe()
            plugins = event.plugins_name
            if (
                astrhe is not None and astrhe.enabled()
                and (plugins is None or "astrbot_plugin_astrhe" in plugins)
                and await astrhe.access.allows(umo)
            ):
                await astrhe.injector.inject_day_context(event, req)

        # 2. 持聊天回合的主脑锁后生成点名卡片：触发事实写 prompt 落盘，前情作临时块本轮可见
        mention_meta = (
            event.get_extra("irmia_mention_meta")
            if hasattr(event, "get_extra")
            else None
        )
        if isinstance(mention_meta, dict):
            mention_notice = await build_mention_notice(
                store=self.store,
                sid=umo,
                meta=mention_meta,
                cfg=cfg,
                bot_self_ids=self._bot_self_ids,
                tz_name=self.tz_name(),
                captioner=self.captioner,
            )
            event.set_extra("irmia_mention_notice", mention_notice)
            req.prompt = mention_notice.permanent_prompt
            if isinstance(getattr(req, "image_urls", None), list):
                req.image_urls.clear()
            if isinstance(getattr(req, "audio_urls", None), list):
                req.audio_urls.clear()
            if isinstance(getattr(req, "extra_user_content_parts", None), list):
                req.extra_user_content_parts[:] = [
                    p
                    for p in req.extra_user_content_parts
                    if not str(getattr(p, "text", "")).startswith(
                        ("<Quoted Message>", "<image_caption>", "[Audio Attachment]", "[File Attachment]", "[Video Attachment]")
                    )
                ]
                if mention_notice.temp_context:
                    temp_part = TextPart(text=mention_notice.temp_context)
                    temp_part.mark_as_temp()
                    req.extra_user_content_parts.append(temp_part)
        elif umo and not is_autonomous and not umo.startswith(("irmia:", "cron:")):
            _, mtype, _ = parse_umo(umo)
            if "group" not in mtype.lower():
                sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "")
                sender_name = str(getattr(event, "get_sender_name", lambda: "")() or "")
                who = self.store.resolve_person_name(
                    sender_id, sender_name, "", cfg.contacts_map
                )
                def _batched_extra(key: str) -> Any:
                    return (
                        event.get_extra(key)
                        if hasattr(event, "get_extra")
                        else None
                    )

                batched_texts = _batched_extra("irmia_batched_private_texts")
                if isinstance(batched_texts, list) and len(batched_texts) > 1:
                    body = "\n".join(batched_texts)
                else:
                    body = req.prompt or ""
                req.prompt = f"[私聊 · {who} · sid {umo}]\n{body}"

                # 合并攒批窗口内全部私聊事件的图片到 leader 的 req.image_urls
                batched_images = _batched_extra("irmia_batched_private_images")
                if isinstance(batched_images, list) and isinstance(
                    getattr(req, "image_urls", None), list
                ):
                    curr_imgs = set(req.image_urls)
                    for u in batched_images:
                        if u and str(u) not in curr_imgs:
                            curr_imgs.add(str(u))
                            req.image_urls.append(str(u))

        # 3. 静态 SELF_BRIEF 幂等放入 system_prompt（保护前缀缓存），动态此刻层与工作目录说明放入 extra_user_content_parts
        self_brief = build_self_brief(
            cfg.intercept_direct_reply,
            cfg.topic_max_chars,
            mention_inline=cfg.mention_inline_enabled,
            segment_msg_count=cfg.segment_msg_count,
            topic_summary_enabled=cfg.topic_summary_enabled,
            active_followup=cfg.active_window_sec > 0,
        )
        workspace_note = ""
        if hasattr(req, "system_prompt"):
            sys_p = str(getattr(req, "system_prompt", "") or "")
            m = WORKSPACE_NOTE_RE.search(sys_p)
            if m:
                workspace_note = m.group(0).strip()
                sys_p = sys_p[: m.start()] + sys_p[m.end() :]
            if SELF_BRIEF_HEADER not in sys_p:
                sys_p = f"{sys_p}\n\n{self_brief}" if sys_p else self_brief
            req.system_prompt = sys_p
            include_brief_in_extra = False
        else:
            include_brief_in_extra = True

        if hasattr(req, "extra_user_content_parts"):
            sessions = await self.store.list_sessions(
                self.day_start_ts(cfg), include_unread=True
            )
            tz = self.tz_name()
            parts = []
            if include_brief_in_extra:
                parts.append(self_brief)
            if is_wake:
                wake_line = "这次是你自己醒来的，没有人在等你回话。"
            elif is_cron:
                wake_line = f"这次是定时任务唤醒（目标会话：{umo}）。"
            else:
                wake_line = f"这次叫醒你的会话：{umo}"
            parts.extend(
                [
                    "=== [IRMIA] 当前状态 ===",
                    format_clock_line(time.time(), tz),
                    wake_line,
                    render_session_list(
                        sessions,
                        lambda s: self.store.resolve_session_name(
                            s.umo,
                            s.group_name,
                            s.last_sender_id,
                            s.last_sender_name,
                            cfg.contacts_map,
                            with_last_sender=True,
                        ),
                        tz,
                        cfg.session_list_max,
                        show_topic=cfg.topic_summary_enabled,
                    ),
                ]
            )
            if workspace_note:
                parts.append(workspace_note)
            part = TextPart(text="\n\n".join(parts))
            part.mark_as_temp()
            req.extra_user_content_parts.append(part)

    async def _master_conversation(self, master_umo: str) -> Any:
        """取得主脑当前对话；历史写入仍由 AstrBot 的存储管理。"""
        manager = self.context.conversation_manager
        cid = await manager.get_curr_conversation_id(master_umo)
        if not cid:
            cid = await manager.new_conversation(master_umo)
        return await manager.get_conversation(master_umo, cid)

    # 钩子 4：工具回执记账

    async def on_llm_tool_respond(
        self, event: Any, tool: Any, tool_args: Any, tool_result: Any
    ) -> None:
        """记录 send_message_to_user 成功回执：标记已发当前窗口并记账。"""
        if is_internal_silent_event(event):
            return
        cfg = self.cfg()
        if not cfg.enabled:
            return
        if getattr(tool, "name", "") != "send_message_to_user":
            return

        try:
            content = getattr(tool_result, "content", None)
            if content is not None and isinstance(content, list):
                res_text = " ".join(
                    str(getattr(c, "text", "")) for c in content
                ).strip()
            else:
                res_text = str(tool_result or "").strip()

            if alarm_job := event.get_extra("irmia_own_alarm"):
                self.alarms.record_delivery(
                    alarm_job, "sent" if res_text.startswith(SEND_OK_PREFIX) else "failed",
                )
            if not res_text.startswith(SEND_OK_PREFIX):
                return
            target_umo = res_text[len(SEND_OK_PREFIX) :].strip()
            # 发送成功即标记（图片/表情包也算），与能否提取出文字、记账是否成功无关
            current_umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            if target_umo == current_umo and hasattr(event, "set_extra"):
                event.set_extra("irmia_sent_current_session", True)

            args = tool_args if isinstance(tool_args, dict) else {}
            msgs = args.get("messages", [])
            text_parts: list[str] = []
            if isinstance(msgs, list):
                for m in msgs:
                    if not isinstance(m, dict):
                        continue
                    k = str(m.get("type", "")).lower()
                    if k == "plain":
                        text_parts.append(str(m.get("text", "") or ""))
                    elif k == "mention_user":
                        text_parts.append(f"[@{m.get('mention_user_id', '')}]")
                    else:
                        text_parts.append(f"[{k}]")
            spoken_text = "".join(text_parts).strip()
            if spoken_text:
                await self._record_bot_speech(target_umo, spoken_text, cfg=cfg)
        except Exception as exc:
            self.logger.debug(f"[IRMIA] 处理 send_message_to_user 回执异常: {exc}")

    # 钩子 5：发送前拦截与发送后记账

    def _install_send_message_patch(self) -> None:
        if self.context is None or not hasattr(self.context, "send_message"):
            return
        if getattr(self.context, "_irmia_send_patched", False):
            return
        original = self.context.send_message
        self._original_send_message = original
        setattr(self.context, "_irmia_send_patched", True)
        self.context.send_message = _SendMessagePatchProxy(self, original)

    async def _handle_send_message(
        self, session: Any, message_chain: Any, original: Any
    ) -> Any:
        cfg = self.cfg()
        ev = self._current_chat_event.get()
        if message_chain is not None and ev is not None and not is_internal_silent_event(ev):
            blocked = self._blocked_internal_log(ev, message_chain, cfg=cfg)
            if blocked:
                # 抛错而不是假装成功：假装成功会让上游把这段日志记成"已发送"，
                # 留下一份假的送达记录；抛错能如实告诉模型这条路走不通。
                self.logger.warning(
                    f"[IRMIA 拦截内部日志外发] target={session} 文本={blocked[:80]}"
                )
                raise RuntimeError(
                    "internal-log blocked: 以 [IRMIA Wake]/[管家任务通知]/"
                    "[CronJob]/[BackgroundTask] 开头的工作小结不允许外发，"
                    "它只属于对话历史与日志。若确实要和人说话，请换成正常的聊天内容；"
                    "没事就输出 [SILENT] 结束本轮。"
                )
        if cfg.enabled and cfg.intercept_direct_reply:
            if (
                ev is not None
                and not is_internal_silent_event(ev)
                and not self._is_autonomous_event(ev)
            ):
                ev_umo = str(getattr(ev, "unified_msg_origin", "") or "").strip()
                if (
                    ev_umo
                    and str(session) == ev_umo
                    and not ev.get_extra("irmia_in_decorating")
                ):
                    chain = getattr(message_chain, "chain", None)
                    if chain:
                        buffered = ev.get_extra("irmia_buffered_tool_chain", [])
                        if not isinstance(buffered, list):
                            buffered = []
                        buffered.extend(chain)
                        ev.set_extra("irmia_buffered_tool_chain", buffered)
                        ev.set_extra("irmia_sent_current_session", True)
                        return True
        return await original(session, message_chain)

    def _blocked_internal_log(
        self, event: Any, message_chain: Any, cfg: IrmiaConfig | None = None
    ) -> str:
        """自主唤醒 / 定时任务轮里命中内部日志前缀时，返回被拦文本，否则空串。

        心跳小结（`[IRMIA Wake]`）、女仆通知（`[管家任务通知]`）、定时任务
        总结（`[CronJob]`）、后台任务总结（`[BackgroundTask]`）会被写回主脑
        对话历史；模型读到这些条目后可能原样调 `send_message_to_user` 发出去，
        等于把自己的工作日志当聊天消息推给用户。这类文本只该留在历史与日志里。
        """
        try:
            eff_cfg = cfg if cfg is not None else self.cfg()
            if not eff_cfg.enabled:
                return ""
            try:
                text = str(message_chain.get_plain_text() or "").strip()
            except Exception:
                return ""
            if not is_internal_log_text(text):
                return ""
            if not self._is_autonomous_event(event):
                return ""
            return text
        except Exception as exc:  # noqa: BLE001 - 闸门自身出错不能连累正常发送
            self.logger.debug(f"[IRMIA] 内部日志闸门异常: {exc!r}")
            return ""

    @staticmethod
    def _is_autonomous_event(event: Any) -> bool:
        """判断是否是自主唤醒 / 定时任务这类非用户触发的轮次。"""
        if event is None:
            return False
        if is_cron_event(event) or event.__class__.__name__ == "HeartbeatWakeEvent":
            return True
        try:
            return bool(event.get_extra("irmia_wake"))
        except Exception:
            return False

    def _uninstall_send_message_patch(self) -> None:
        if self.context is not None and getattr(self.context, "_irmia_send_patched", False):
            original = getattr(self, "_original_send_message", None)
            if (
                getattr(original, "__self__", None) is self.context
                and hasattr(type(self.context), "send_message")
            ):
                if "send_message" in getattr(self.context, "__dict__", {}):
                    delattr(self.context, "send_message")
            elif original is not None:
                self.context.send_message = original
            self._original_send_message = None
            setattr(self.context, "_irmia_send_patched", False)

    async def _flush_unconsumed_buffered_chain(self, event: Any) -> None:
        """补发未进入最终装饰步骤的暂存回复，发送成功后再清空缓存。"""
        if not hasattr(event, "get_extra"):
            return
        buffered = event.get_extra("irmia_buffered_tool_chain")
        if not isinstance(buffered, list) or not buffered:
            return
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if not umo or self.context is None or not hasattr(self.context, "send_message"):
            return

        event.set_extra("irmia_in_decorating", True)
        message_chain = MessageChain(chain=list(buffered))
        try:
            sent = await self.context.send_message(umo, message_chain)
        except Exception as exc:
            self.logger.debug(f"[IRMIA] 暂存回复补发异常: {exc!r}")
            sent = False

        if sent:
            event.set_extra("irmia_buffered_tool_chain", [])
        else:
            self.logger.info(f"[IRMIA] 暂存回复补发失败，保留 {len(buffered)} 个组件")

    async def on_llm_response(self, event: Any, resp: Any = None) -> None:
        """标记已进入最终回复步。"""
        if is_internal_silent_event(event) or not self.cfg().enabled:
            return
        if hasattr(event, "set_extra"):
            event.set_extra("irmia_final_llm_resp", True)

    async def on_decorating_result(self, event: Any) -> None:
        """处理最终回复步的 [SILENT] 整链丢弃与工具回复回流。

        1. 在 OnLLMResponseEvent 触发前（即模型仍在调用工具的中间步骤），正文照常放行，
           但延后置位 irmia_in_decorating，避免 intercept_direct_reply 的暂存回流提前失效。
        2. 最终步若模型曾通过 send_message_to_user 发往当前唤醒窗口，暂存的真实回复链在此处替换掉
           模型末尾的自言自语总结，继续交给后续装饰钩子（表情包替换、分段发送）。
        """
        if is_internal_silent_event(event):
            return
        cfg = self.cfg()
        if not cfg.enabled:
            return
        if hasattr(event, "get_extra") and event.get_extra("handlers_parsed_params"):
            return

        result = getattr(event, "get_result", lambda: None)()
        if result is None or not getattr(result, "chain", None):
            return
        if not result.is_llm_result():
            return

        try:
            plain_text = result.get_plain_text().strip()
        except Exception:
            plain_text = ""

        # 工具调用中间步的文本照常发给用户；装饰阶段标记仍留到收尾步再置位，
        # 否则 intercept_direct_reply 的暂存回流会提前失效。
        is_final = (
            event.get_extra("irmia_final_llm_resp")
            if hasattr(event, "get_extra")
            else None
        )
        if is_final is False:
            return

        if hasattr(event, "set_extra"):
            event.set_extra("irmia_in_decorating", True)

        if cfg.intercept_direct_reply and event.get_extra("irmia_sent_current_session"):
            if hasattr(event, "set_extra"):
                event.set_extra("_send_message_to_user_current_session_plain_texts", [])
            buffered = event.get_extra("irmia_buffered_tool_chain")
            if isinstance(buffered, list) and buffered:
                if plain_text:
                    self.logger.info(
                        f"[IRMIA 工具回复回流流水线，收起末尾文字] {plain_text}"
                    )
                result.chain = list(buffered)
                event.set_extra("irmia_buffered_tool_chain", [])
                return
            if plain_text:
                self.logger.info(f"[IRMIA 已用工具回复当前窗口，收起末尾文字] {plain_text}")
            result.chain = []
            return

        if "[SILENT]" in plain_text:
            self.logger.info(
                f"[IRMIA 沉默] 主脑选择保持沉默 ({getattr(event, 'unified_msg_origin', '')})"
            )
            result.chain = []
            return

    async def on_after_message_sent(self, event: Any) -> None:
        """直出回复落地后补记进兜底账本，已由工具回执记账的回流回复不重复写入。"""
        cfg = self.cfg()
        if is_internal_silent_event(event) or not cfg.enabled:
            return
        if cfg.intercept_direct_reply and event.get_extra("irmia_sent_current_session"):
            return
        result = getattr(event, "get_result", lambda: None)()
        if result is None or not getattr(result, "chain", None):
            return
        try:
            if not result.is_model_result():
                return
            plain_text = result.get_plain_text().strip()
            if not plain_text:
                return
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            await self._record_bot_speech(umo, plain_text, cfg=cfg)
        except Exception:
            pass

    # 心跳后台循环

    def _start_heartbeat_loop(self) -> None:
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        """按抽签间隔循环抽签；单拍异常只记日志，下一拍照常继续。"""
        while True:
            await asyncio.sleep(self.cfg().heartbeat_tick_sec)
            try:
                await self._heartbeat_tick()
            except Exception as exc:
                self.logger.error(f"[IRMIA] 心跳本拍异常: {exc!r}")

    def local_hour(self) -> int:
        """按 AstrBot 配置的时区取当前小时（0~23）。"""
        tz, _ = resolve_tz(self.tz_name())
        return datetime.now(tz=tz).hour

    def day_start_ts(self, cfg: IrmiaConfig) -> float:
        """今天从静默结束那个整点算起；还没到那个点就算昨天。"""
        tz, _ = resolve_tz(self.tz_name())
        now = datetime.now(tz=tz)
        start = now.replace(
            hour=cfg.heartbeat_quiet_end_hour, minute=0, second=0, microsecond=0
        )
        if start > now:
            start -= timedelta(days=1)
        return start.timestamp()

    def in_quiet_window(self, cfg: IrmiaConfig) -> bool:
        """判断当前是否处于心跳静默窗口（窗口关闭时恒为 False）。"""
        if not cfg.heartbeat_quiet_enabled:
            return False
        return is_in_quiet_window(
            self.local_hour(),
            cfg.heartbeat_quiet_start_hour,
            cfg.heartbeat_quiet_end_hour,
        )

    async def _vision_cache_note(self, cfg: IrmiaConfig) -> str:
        """在线程池查询留底和描述缓存数量，生成状态说明。"""
        kept, desc = await asyncio.to_thread(self.vision_store.stats)
        ttl = (
            f"未使用 {cfg.vision_cache_ttl_days} 天后清理"
            if cfg.vision_cache_ttl_days > 0
            else "不过期"
        )
        return f"留底 {kept} 张（保留 {cfg.image_keep_days} 天），描述缓存 {desc} 条（{ttl}）"

    async def _maybe_cleanup_vision(self, cfg: IrmiaConfig) -> None:
        """启动及每小时清理 Mia 自己的留底图和描述缓存。"""
        now = time.time()
        if now - self._vision_cleanup_at < 3600:
            return
        removed = await asyncio.to_thread(
            self.vision_store.cleanup, cfg.image_keep_days, cfg.vision_cache_ttl_days
        )
        self._vision_cleanup_at = now
        if any(removed):
            self.logger.info(
                f"[IRMIA] 清理留底行 {removed[0]} 条、图片 {removed[1]} 张、描述 {removed[2]} 条"
            )

    def quiet_window_note(self, cfg: IrmiaConfig) -> str:
        """生成状态摘要里那行静默窗口说明。"""
        if not cfg.heartbeat_quiet_enabled:
            return "夜间静默：关闭（全天按概率自然呼吸）"
        window = (
            f"{cfg.heartbeat_quiet_start_hour:02d}:00~"
            f"{cfg.heartbeat_quiet_end_hour:02d}:00"
        )
        state = "当前在静默中（心跳已暂停）" if self.in_quiet_window(cfg) else "当前不在静默窗口"
        return f"夜间静默：{window}（{state}）"

    async def _heartbeat_tick(self) -> None:
        cfg = self.cfg()
        if not cfg.enabled:
            return
        await self._maybe_cleanup_vision(cfg)
        if not cfg.heartbeat_enabled:
            return
        # 正在和人聊、已有唤醒进行中或尚未绑定主脑时跳过，不推进抽签周期
        if self._brain_lock.locked() or self._wake_running or not await self.resolve_master_umo():
            return

        # 夜间静默窗口：窗口内先确保心率归零一次，然后整拍跳过，不抽签
        if self.in_quiet_window(cfg):
            if not self._was_in_quiet:
                # 进窗口：把安静计时归零。否则窗口里会累积出一发必中的概率。
                self.heartbeat.note_activity()
                self._was_in_quiet = True
                self.logger.info(
                    f"[IRMIA] 进入夜间静默窗口 "
                    f"{cfg.heartbeat_quiet_start_hour:02d}:00~"
                    f"{cfg.heartbeat_quiet_end_hour:02d}:00，本拍起暂停心跳"
                )
            return
        if self._was_in_quiet:
            # 出窗口：再归零一次，让早晨第一拍的命中概率从 floor 重新开始爬
            self.heartbeat.note_activity()
            self._was_in_quiet = False
            self.logger.info("[IRMIA] 已离开夜间静默窗口，心跳恢复正常呼吸")

        firing = self.heartbeat.sample_tick()
        if firing is None:
            return
        self.logger.info(
            f"[IRMIA 心跳触发] 安静 {firing.quiet_seconds:.0f}s, "
            f"p={firing.probability:.4f}, roll={firing.roll:.4f}"
        )
        await self.trigger_wake_turn(firing=firing)

    async def trigger_wake_turn(self, *, firing: HeartbeatFiring) -> str:
        """发起静默唤醒：思考与聊天并行，仅末尾小结写回取锁、排在聊天之后。"""
        master_umo = await self.resolve_master_umo()
        if not master_umo:
            return "还没有绑定全局主脑会话（管理员先私聊一次，或在配置里填写 master_umo），本次不唤醒。"
        if self._wake_running:
            return "上一次唤醒还没结束，这次先不叫醒。"
        self._wake_running = True
        try:
            return await self._run_wake_turn(master_umo, firing)
        finally:
            self._wake_running = False

    async def run_master_agent_turn(
        self,
        event: AgentWakeupEvent,
        *,
        req: ProviderRequest,
        max_steps: int,
        cfg: IrmiaConfig,
        scene: str,
        attach_send_tool: bool = True,
    ) -> Any:
        """运行不自动保存的主脑快照，仍由原生入口组装并过滤工具。"""
        if cfg.heartbeat_provider_id:
            if self.context.get_provider_by_id(cfg.heartbeat_provider_id) is None:
                self.logger.warning(f"[AstrMia] {scene}模型未配置：{cfg.heartbeat_provider_id}")
                return None
            event.set_extra("selected_provider", cfg.heartbeat_provider_id)
        if event.get_extra("irmia_wake") and not self._heartbeat_session_allowed(event):
            return None
        admitted = await prepare_agent_input(self.context, event, streaming=False)
        if admitted is None or (event.plugins_name is not None and PLUGIN_NAME not in event.plugins_name):
            return None
        config = replace(
            MainAgentBuildConfig.from_config(self.context.get_config(umo=event.unified_msg_origin)),
            call_request_hook=True,
            enable_message_delivery=attach_send_tool,
            streaming_response=False,
            validate_provider_endpoint=True,
        )
        token = self._current_chat_event.set(event)
        try:
            result = await build_main_agent(
                event=event, plugin_context=self.context, config=config, req=req,
                plugin_tools=admitted.plugin_tools, plugin_skills=admitted.plugin_skills,
            )
            if result is None:
                return None
            runner = result.agent_runner
            runner.run_context.context.permissions = admitted.permissions
            async for _ in runner.step_until_done(max_steps):
                pass
            return runner
        finally:
            self._current_chat_event.reset(token)

    def _heartbeat_session_allowed(self, event: AgentWakeupEvent) -> bool:
        """心跳从内部发起，仍遵守主脑会话的宿主名单。"""
        settings = self.context.get_config(umo=event.unified_msg_origin).get("platform_settings", {})
        target = {event.unified_msg_origin, event.session.session_id}
        if target & {str(x).strip() for x in settings.get("id_blacklist") or ()}:
            return False
        whitelist = {str(x).strip() for x in settings.get("id_whitelist") or () if str(x).strip()}
        if not settings.get("enable_id_white_list") or not whitelist or event.get_platform_name() == "webchat":
            return True
        if AgentPermissions.from_event(event).is_admin:
            exemption = "wl_ignore_admin_on_friend" if event.is_private_chat() else "wl_ignore_admin_on_group"
            if settings.get(exemption):
                return True
        return bool(target & whitelist)

    async def persist_master_summary(self, cid: str, text: str, *, message_id: str | None = None) -> None:
        """在最新的主脑历史末尾追加小结，不覆盖并行聊天。"""
        async with self._brain_lock:
            await self.context.conversation_manager.append_message(
                text, cid=cid, message_id=message_id,
            )

    async def _run_unbound_cron(self, event: AgentWakeupEvent) -> bool:
        """接管未绑定原生会话的宿主任务；已有执行所有者的任务不碰。"""
        cfg = self.cfg()
        if not cfg.takeover_cron or event.agent_session is not None:
            return False
        master_umo = await self.resolve_master_umo(cfg)
        if not master_umo:
            return False
        event.set_extra("irmia_native_cron", True)
        try:
            master = await self._master_conversation(master_umo)
            req = ProviderRequest(prompt=event.message_str, contexts=_parse_conv_history(master))
            runner = await self.run_master_agent_turn(
                event, req=req, max_steps=cfg.wake_max_steps, cfg=cfg, scene="定时任务",
            )
            result = runner.get_final_llm_resp() if runner else None
            if result and result.role == "assistant":
                await self.persist_master_summary(
                    master.cid, f"[CronJob] {event.source_id}：{result.completion_text or '已完成'}",
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception("[AstrMia] 原生定时任务执行失败")
        return True

    async def _run_owned_alarm(self, event: AgentWakeupEvent) -> bool:
        """只消费本插件名下确实已派发的闹钟，不处理其他插件的任务。"""
        job_id = event.source_id
        target = event.unified_msg_origin
        if not job_id or self.alarms.lookup(job_id, target) is None:
            return False
        alarm = self.alarms.claim(job_id, target)
        if alarm is None:
            return True

        event.set_extra("irmia_own_alarm", job_id)
        outcome = "failed"
        try:
            if alarm["run_at"]:
                await self.context.cron_manager.update_job(job_id, enabled=False)
            master_umo = await self.resolve_master_umo()
            if not master_umo:
                self.logger.warning("[AstrMia] 未绑定主脑，闹钟未执行")
                return True
            master = await self._master_conversation(master_umo)
            # 卡片只进入不落盘的执行快照。
            req = ProviderRequest(prompt=alarm["note"], contexts=_parse_conv_history(master))
            cfg = self.cfg()
            runner = await self.run_master_agent_turn(
                event, req=req, max_steps=cfg.wake_max_steps, cfg=cfg, scene="闹钟",
            )
            result = runner.get_final_llm_resp() if runner is not None else None
            if result is not None and result.role == "assistant":
                text = result.completion_text.strip() if result.completion_text else ""
                summary = f"[CronJob] AstrMia 闹钟 #{alarm['id']}：{text}" if text else f"[CronJob] AstrMia 闹钟 #{alarm['id']} 已完成。"
                await self.persist_master_summary(master.cid, summary)
                outcome = "completed"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            self.logger.error(f"[AstrMia] 闹钟 #{alarm['id']} 执行失败：{exc}")
        finally:
            self.alarms.settle(job_id, outcome)
        return True

    async def _run_wake_turn(
        self,
        master_umo: str,
        firing: HeartbeatFiring,
    ) -> str:
        """不持主脑锁跑原生 Agent 唤醒，做过事则在末尾排队写入轻量小结。"""
        cfg = self.cfg()
        session = MessageSession.from_str(master_umo)
        platform = self.context.get_platform_inst(session.platform_id)
        if platform is None:
            return "主脑会话的消息平台未启用，本次不唤醒。"
        prompt_template = cfg.heartbeat_prompt
        astrhe = self._active_astrhe()
        if prompt_template == DEFAULT_HEARTBEAT_PROMPT and (astrhe is None or not astrhe.enabled()):
            prompt_template = STANDALONE_HEARTBEAT_PROMPT
        prompt_text = render_heartbeat_prompt(prompt_template, firing.quiet_seconds, firing.idle_ticks)
        wake_event = HeartbeatWakeEvent(
            context=self.context, session=session, platform_meta=platform.meta(),
            prompt=prompt_text, source="plugin", source_id=PLUGIN_NAME, role="admin",
        )
        wake_event.set_extra("irmia_wake", True)
        master = await self._master_conversation(master_umo)
        req = ProviderRequest(prompt=prompt_text, contexts=_parse_conv_history(master))

        runner = await self.run_master_agent_turn(
            wake_event,
            req=req,
            max_steps=cfg.wake_max_steps,
            cfg=cfg,
            scene="唤醒",
            attach_send_tool=True,
        )
        if runner is None:
            return "构建主 Agent 失败（可能未配置可用模型提供商）。"

        llm_resp = runner.get_final_llm_resp()
        reply_text = (
            llm_resp.completion_text.strip()
            if llm_resp and llm_resp.completion_text
            else ""
        )
        if "[SILENT]" in reply_text:
            reply_text = ""

        # 空拍（没调过工具）不调小结模型、不往主脑历史写任何东西
        if req.tool_calls_result:
            await self._append_wake_summary(
                master_umo, master.cid, req, prompt_text, reply_text, cfg
            )
        return reply_text or "（安静结束本拍，未外发消息）"

    async def _append_wake_summary(
        self,
        master_umo: str,
        cid: str,
        req: Any,
        prompt_text: str,
        reply_text: str,
        cfg: IrmiaConfig,
    ) -> None:
        """锁外生成轻量小结，锁内重读最新主脑历史并追加；生成失败只记日志。"""
        provider = await self.topic_summarizer.resolve_provider(
            master_umo, cfg.heartbeat_provider_id
        )
        if provider is None:
            self.logger.warning("[IRMIA] 唤醒小结跳过：没有可用的心跳模型")
            return
        material = build_wake_material(prompt_text, req.tool_calls_result, reply_text)
        try:
            summary = await summarize_wake(
                provider,
                material,
                max_chars=cfg.wake_summary_max_chars,
                timeout_sec=cfg.light_timeout_sec,
            )
        except Exception as exc:
            self.logger.warning(f"[IRMIA] 唤醒小结失败，本拍不写入上下文: {exc!r}")
            return
        if not summary:
            return
        await self.persist_master_summary(cid, f"[IRMIA Wake] {summary}")
        self.logger.info(f"[IRMIA 唤醒小结] {summary}")

    # 状态诊断

    async def status_report(self) -> str:
        """生成 /astrmia status 状态摘要文本。"""
        cfg = self.cfg()
        master_umo = await self.resolve_master_umo()
        dist = self.heartbeat.distribution()
        quiet_min = self.heartbeat.quiet_ms() / 60_000.0
        cur_p = self.heartbeat.current_probability()
        sessions = await self.store.list_sessions(
            self.day_start_ts(cfg), include_unread=True
        )
        lines = [
            "=== AstrMia 运行状态 ===",
            f"总开关：{'开启' if cfg.enabled else '关闭'}",
            f"全局主脑会话：{master_umo or '（待管理员首次私聊自动绑定）'}",
            f"话题概括：{'开启' if cfg.topic_summary_enabled else '关闭'}",
            f"工具已发到当前窗口时收起末尾回复：{'开启' if cfg.intercept_direct_reply else '关闭（默认直出，输出 [SILENT] 静默）'}",
            f"自主唤醒：{'开启' if cfg.heartbeat_enabled else '关闭'} "
            f"（区间 {dist.floor_ms / 60000:.0f}~{dist.ceil_ms / 60000:.0f}m · "
            f"目标均值 {dist.mean_ms / 60000:.1f}m · α={dist.alpha:.4f}）",
            self.quiet_window_note(cfg),
            f"识图缓存：{await self._vision_cache_note(cfg)}",
            f"当前空闲时长：{quiet_min:.1f} 分钟（下次抽签命中概率 p={cur_p:.3f}，本轮空闲期内已唤醒 {self.heartbeat.idle_ticks} 次）",
            f"已知外部会话数：{len(sessions)}",
        ]
        for s in sessions[: cfg.session_list_max]:
            name = self.store.resolve_session_name(
                s.umo,
                s.group_name,
                s.last_sender_id,
                s.last_sender_name,
                cfg.contacts_map,
            )
            topic_str = (
                f" · 话题：{s.topic}" if cfg.topic_summary_enabled and s.topic else ""
            )
            seg_str = (
                f"今天 {s.today_segments} 段 / 历史 {s.history_segments} 段"
                if cfg.topic_summary_enabled and is_group_umo(s.umo)
                else ("群聊" if is_group_umo(s.umo) else "私聊")
            )
            lines.append(
                f"  - {name} ({s.umo})：{seg_str} / 未读 {s.unread} / 总计 {s.total_messages}{topic_str}"
            )
        return "\n".join(lines)
