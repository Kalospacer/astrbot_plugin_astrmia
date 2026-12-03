"""用真实宿主定时器验证归属和单次闹钟状态。"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncio
import logging

import pytest
from astrbot.core.cron.manager import CronJobManager
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import LLMResponse

from irmia.cron_bridge import is_cron_event
from irmia.runtime import IrmiaRuntime

UMO = "local:FriendMessage:fixture"


class Caller:
    role = "admin"
    unified_msg_origin = UMO

    def get_sender_id(self):
        return "fixture"

    def get_extra(self, _):
        return None


@pytest.mark.asyncio
async def test_one_shot_manual_dispatch_claim_summary_and_no_repeat(tmp_path):
    db = SQLiteDatabase(str(tmp_path / "host.db"))
    await db.initialize()
    manager = CronJobManager(db)
    queue = asyncio.Queue()
    meta = PlatformMetadata(name="webchat", description="offline fixture", id="local")
    ctx = SimpleNamespace(
        cron_manager=manager,
        get_event_queue=lambda: queue,
        get_platform_inst=lambda _: SimpleNamespace(meta=lambda: meta),
        get_config=lambda **kw: {"admins_id": ["fixture"]},
    )
    await manager.start(ctx)
    runtime = IrmiaRuntime(
        ctx,
        {"master_umo": UMO, "heartbeat_enabled": False},
        logging.getLogger(__name__),
        data_dir=tmp_path / "plugin",
    )
    runtime._master_conversation = AsyncMock(
        return_value=SimpleNamespace(cid="brain", history=[])
    )
    runtime.run_master_agent_turn = AsyncMock(
        return_value=SimpleNamespace(
            get_final_llm_resp=lambda: LLMResponse(
                role="assistant", completion_text="完成"
            ),
        )
    )
    runtime.persist_master_summary = AsyncMock()
    try:
        when = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        result = await runtime.alarms.execute(
            Caller(),
            "create",
            run_at=when,
            background="样本",
            purpose="定时",
            how="只运行一次",
        )
        assert "已设置" in result
        job = (await manager.list_jobs())[0]
        await manager.run_job_now(job.job_id)
        event = await asyncio.wait_for(queue.get(), 2)
        assert (
            is_cron_event(event)
            and event.source_id == job.job_id
            and event.role == "admin"
        )
        assert await runtime._run_owned_alarm(event)
        assert await runtime._run_owned_alarm(event)
        runtime.run_master_agent_turn.assert_awaited_once()
        runtime.persist_master_summary.assert_awaited_once()
        assert manager.get_next_run_time(job.job_id) is None
        assert runtime.alarms.lookup(job.job_id, UMO)["state"] == "completed"
        assert runtime.alarms.lookup(job.job_id, UMO)["delivery"] == ""

        other = await manager.add_active_job(
            name="foreign",
            cron_expression=None,
            run_once=True,
            run_at=datetime.now(UTC) + timedelta(hours=1),
            payload={"session": UMO, "origin": "tool"},
        )
        await manager.run_job_now(other.job_id)
        foreign = await asyncio.wait_for(queue.get(), 2)
        assert not await runtime._run_owned_alarm(foreign)
        runtime.run_master_agent_turn.assert_awaited_once()
    finally:
        await runtime.terminate()
        await manager.shutdown()
        await db.engine.dispose()
