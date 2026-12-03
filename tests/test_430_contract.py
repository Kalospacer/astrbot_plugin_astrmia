"""4.30.2 上独立加载、信箱持久化和工具契约。"""

import asyncio
from types import SimpleNamespace

from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.star.star_tools import StarTools

from irmia.config import DEFAULT_HEARTBEAT_PROMPT, load_irmia_config
from irmia.runtime import HeartbeatWakeEvent, IrmiaRuntime
from irmia.store import IrmiaStore


def test_runtime_uses_native_data_root_and_event(tmp_path, monkeypatch):
    monkeypatch.setattr(StarTools, "get_data_dir", lambda name: tmp_path / name)
    rt = IrmiaRuntime(context=None, config={}, logger=SimpleNamespace())
    assert rt.store.data_dir == tmp_path / "astrbot_plugin_astrmia"
    assert issubclass(HeartbeatWakeEvent, AgentWakeupEvent)


def test_local_ledger_owns_recall_and_duplicate_identity(tmp_path):
    async def run():
        store = IrmiaStore(tmp_path)
        umo = "local:GroupMessage:example"
        try:
            await store.open()
            await store.ensure_message_recorded(
                umo=umo, text="first", platform_message_id="1"
            )
            message = await store.ensure_message_recorded(
                umo=umo, text="next", platform_message_id="2"
            )
            await store.ensure_message_recorded(
                umo=umo, text="next", platform_message_id="2"
            )
            assert len(store.fetch_messages(umo)) == 2
            assert store.count_unread(umo, message - 1) == 1
            assert await store.recall_message(umo, "2")
            assert store.count_unread(umo, message - 1) == 0
        finally:
            await store.close()

    asyncio.run(run())


def test_restored_heartbeat_uses_old_tool_names():
    assert "astrhe_read_todos" in DEFAULT_HEARTBEAT_PROMPT
    candidate_default = DEFAULT_HEARTBEAT_PROMPT.replace("astrhe_", "astrmia_")
    assert load_irmia_config({"heartbeat_prompt": candidate_default}).heartbeat_prompt == DEFAULT_HEARTBEAT_PROMPT


def test_single_alarm_claim_is_persistent(tmp_path):
    from irmia.alarms import MiaAlarms

    store = IrmiaStore(tmp_path)
    alarms = MiaAlarms(store, None, lambda: "UTC")
    with store.transaction() as db:
        db.execute(
            "INSERT INTO mia_alarms(job_id,target_umo,creator,note,run_at) VALUES(?,?,?,?,?)",
            (
                "job",
                "p:FriendMessage:example",
                "member",
                "test",
                "2035-01-01T00:00:00+00:00",
            ),
        )
    assert alarms.claim("job", "p:FriendMessage:elsewhere") is None
    assert alarms.claim("job", "p:FriendMessage:example") is not None
    assert (
        MiaAlarms(store, None, lambda: "UTC").claim("job", "p:FriendMessage:example")
        is None
    )
    asyncio.run(store.close())
