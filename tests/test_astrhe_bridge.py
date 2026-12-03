"""旧库仅由显式离线导入器读取，保留消息对应的未读与话题位置。"""

import sqlite3

import pytest

from irmia.store import IRMIA_SCHEMA
from ops.import_persistent import ImportPlan, apply_import_plan

UMO = "local:GroupMessage:fixture"


def row(old_id, kind="live", recalled=0):
    return {
        "id": old_id,
        "umo": UMO,
        "platform_id": "local",
        "message_type": "GroupMessage",
        "session_id": "fixture",
        "platform_message_id": str(old_id),
        "sender_id": "13",
        "sender_name": "fixture",
        "sender_card": "",
        "text": f"message-{old_id}",
        "ts": old_id,
        "is_bot": 0,
        "recalled": recalled,
        "source": kind,
    }


def test_explicit_import_translates_unread_and_three_topic_boundaries():
    with sqlite3.connect(":memory:") as dst:
        dst.executescript(IRMIA_SCHEMA)
        dst.execute(
            "INSERT INTO session_state(umo,read_up_to_id,topic_to_id) VALUES(?,?,?)",
            (UMO, 90, 92),
        )
        dst.execute(
            "INSERT INTO topic_segments(umo,start_msg_id,end_msg_id,summary) VALUES(?,?,?,?)",
            (UMO, 90, 92, "old summary"),
        )
        dst.commit()
        plan = ImportPlan(
            "fixture",
            (row(90), row(91, "backfill"), row(92, recalled=1), row(93)),
            (("13", "alias"),),
            (),
        )
        assert apply_import_plan(dst, plan) == {
            "messages": 4,
            "sessions": 1,
            "contacts": 1,
        }
        cutoff, topic = dst.execute(
            "SELECT read_up_to_id,topic_to_id FROM session_state"
        ).fetchone()
        start, end = dst.execute(
            "SELECT start_msg_id,end_msg_id FROM topic_segments"
        ).fetchone()
        assert (cutoff, topic, start, end) == (1, 3, 1, 3)
        unread = dst.execute(
            "SELECT text FROM fallback_messages WHERE id>? AND recalled=0 AND source!='backfill'",
            (cutoff,),
        ).fetchall()
        future_topics = dst.execute(
            "SELECT text FROM fallback_messages WHERE id>?", (topic,)
        ).fetchall()
        assert [r[0] for r in unread] == ["message-93"]
        assert [r[0] for r in future_topics] == ["message-93"]
        assert apply_import_plan(dst, plan) == {"already_imported": 1}
        assert dst.execute("SELECT COUNT(*) FROM fallback_messages").fetchone()[0] == 4


def test_unknown_old_boundary_rejects_whole_import():
    with sqlite3.connect(":memory:") as dst:
        dst.executescript(IRMIA_SCHEMA)
        dst.execute(
            "INSERT INTO session_state(umo,read_up_to_id) VALUES(?,?)", (UMO, 999)
        )
        dst.commit()
        plan = ImportPlan("fixture", (row(90),), (), ())
        with pytest.raises(ValueError, match="#999"):
            apply_import_plan(dst, plan)
        assert dst.execute("SELECT COUNT(*) FROM fallback_messages").fetchone()[0] == 0
