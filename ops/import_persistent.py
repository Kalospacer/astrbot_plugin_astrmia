"""离线导入已确认的 AstrHe 旧数据快照，不在插件启动时调用。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, UTC
from pathlib import Path

from irmia.store import IRMIA_SCHEMA


@dataclass(frozen=True)
class ImportPlan:
    source_id: str
    messages: tuple[dict, ...]
    aliases: tuple[tuple[str, str], ...]
    alarms: tuple[dict, ...]


def build_import_plan(source: Path) -> ImportPlan:
    """只读打开 SQLite 备份，规范化需要保留的长期数据。"""
    source = source.resolve(strict=True)
    if source.with_name(source.name + "-wal").exists():
        raise ValueError("请先制作完整 SQLite 备份，再提供不带 WAL 的快照")
    with source.open("rb") as fp:
        source_id = hashlib.file_digest(fp, "sha256").hexdigest()
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row

        def rows(query: str) -> tuple[dict, ...]:
            return tuple(dict(r) for r in db.execute(query))

        messages = rows("SELECT * FROM messages ORDER BY id")
        aliases = tuple(
            (r["qq"], str(names[0]))
            for r in rows("SELECT qq, aliases_json FROM persons")
            if (names := json.loads(r["aliases_json"] or "[]"))
        )
        alarms = rows(
            "SELECT * FROM alarms WHERE status IN ('scheduled','active','pending','fired') ORDER BY id"
        )
    return ImportPlan(source_id, messages, aliases, alarms)


def apply_import_plan(db: sqlite3.Connection, plan: ImportPlan) -> dict[str, int]:
    """一次事务内导入数据和对应的游标；存在冲突则整批回滚。"""
    db.row_factory = sqlite3.Row
    stamp = "import:astrhe"
    counts: Counter[str] = Counter()
    with db:
        previous = db.execute(
            "SELECT value FROM kv_state WHERE key=?", (stamp,)
        ).fetchone()
        if previous is not None:
            if previous["value"] == plan.source_id:
                return {"already_imported": 1}
            raise ValueError("目标已导入另一份旧账本；请从干净备份重新预检")
        mapping: dict[tuple[str, int], int] = {}
        states = {r["umo"]: r for r in db.execute("SELECT * FROM session_state")}
        live = {r["umo"] for r in plan.messages if r["source"] != "backfill"}
        for row in plan.messages:
            if row["umo"] not in live and row["umo"] not in states:
                continue
            values = {
                k: row[k]
                for k in (
                    "umo",
                    "platform_id",
                    "message_type",
                    "session_id",
                    "platform_message_id",
                    "sender_id",
                    "sender_name",
                    "sender_card",
                    "text",
                    "ts",
                    "is_bot",
                    "recalled",
                    "source",
                )
            }
            if values["platform_message_id"]:
                existing = db.execute(
                    "SELECT id, source, recalled FROM fallback_messages WHERE umo=? AND platform_message_id=?",
                    (row["umo"], values["platform_message_id"]),
                ).fetchone()
            else:
                existing = None
            if existing:
                new_id = existing["id"]
                provenance = (
                    row["source"] if row["source"] != "backfill" else existing["source"]
                )
                db.execute(
                    "UPDATE fallback_messages SET recalled=?,source=? WHERE id=?",
                    (max(existing["recalled"], row["recalled"]), provenance, new_id),
                )
            else:
                new_id = db.execute(
                    "INSERT INTO fallback_messages(umo,platform_id,message_type,session_id,platform_message_id,"
                    "sender_id,sender_name,sender_card,text,ts,is_bot,recalled,source) VALUES("
                    ":umo,:platform_id,:message_type,:session_id,:platform_message_id,:sender_id,:sender_name,"
                    ":sender_card,:text,:ts,:is_bot,:recalled,:source)",
                    values,
                ).lastrowid
                counts["messages"] += 1
            mapping[(row["umo"], row["id"])] = new_id
        last_by_session: dict[str, int] = {}
        for (umo, _), current in mapping.items():
            if current <= last_by_session.get(umo, 0):
                raise ValueError(f"会话 {umo} 的两份账本排序冲突，需先确认消息顺序")
            last_by_session[umo] = current
        sources = last_by_session.keys()

        def mapped(umo: str, old_id: int) -> int:
            if not old_id:
                return 0
            if (umo, old_id) not in mapping:
                raise ValueError(
                    f"会话 {umo} 的旧游标或分段端点 #{old_id} 找不到可导入的原消息"
                )
            return mapping[(umo, old_id)]

        for umo in sources & states.keys():
            state = states[umo]
            old_segments = db.execute(
                "SELECT id,start_msg_id,end_msg_id FROM topic_segments WHERE umo=?",
                (umo,),
            ).fetchall()
            translated = [
                (mapped(umo, r["start_msg_id"]), mapped(umo, r["end_msg_id"]), r["id"])
                for r in old_segments
            ]
            # 先移入本事务的临时编号，避免映射过程中撞上唯一索引。
            for _, _, segment_id in translated:
                db.execute(
                    "UPDATE topic_segments SET end_msg_id=? WHERE id=?",
                    (-segment_id, segment_id),
                )
            for start, end, segment_id in translated:
                db.execute(
                    "UPDATE topic_segments SET start_msg_id=?,end_msg_id=? WHERE id=?",
                    (start, end, segment_id),
                )
            db.execute(
                "UPDATE session_state SET read_up_to_id=?,topic_to_id=? WHERE umo=?",
                (
                    mapped(umo, state["read_up_to_id"]),
                    mapped(umo, state["topic_to_id"]),
                    umo,
                ),
            )
            counts["sessions"] += 1
        for sender_id, alias in plan.aliases:
            counts["contacts"] += db.execute(
                "INSERT OR IGNORE INTO contacts(sender_id,alias) VALUES(?,?)",
                (sender_id, alias),
            ).rowcount
        for row in plan.alarms:
            if (
                row["run_at"] is not None
                and row["run_at"] <= datetime.now(UTC).timestamp()
            ):
                continue
            when = (
                datetime.fromtimestamp(row["run_at"], UTC).isoformat()
                if row["run_at"]
                else ""
            )
            db.execute(
                "INSERT INTO mia_alarms(target_umo,creator,note,run_at,cron,state) VALUES(?,?,?,?,?,'imported')",
                (
                    row["target_umo"],
                    row["creator_id"],
                    row["note_text"],
                    when,
                    row["cron_expression"],
                ),
            )
            counts["alarms_inactive"] += 1
        db.execute(
            "INSERT INTO kv_state(key,value) VALUES(?,?)", (stamp, plan.source_id)
        )
    return dict(counts)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="从旧账本备份离线导入持久数据（默认仅预检）。"
    )
    parser.add_argument("source", type=Path, help="AstrHe SQLite 备份副本")
    parser.add_argument("target", type=Path, help="AstrMia irmia_state.db 备份副本")
    parser.add_argument("--apply", action="store_true", help="写入目标副本，不启动闹钟")
    args = parser.parse_args()
    plan = build_import_plan(args.source)
    target = args.target.resolve(strict=True)
    if target == args.source.resolve():
        parser.error("源文件与目标文件不能相同")
    if target.with_name(target.name + "-wal").exists():
        parser.error("目标文件必须是离线备份副本")
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as source_db:
        with closing(sqlite3.connect(":memory:")) as scratch:
            # 不在真实目标上试跑，在副本内检查所有映射和完整性。
            source_db.backup(scratch)
            scratch.executescript(IRMIA_SCHEMA)
            result = apply_import_plan(scratch, plan)
    if args.apply and "already_imported" not in result:
        with closing(sqlite3.connect(target)) as db:
            db.executescript(IRMIA_SCHEMA)
            result = apply_import_plan(db, plan)
    print(json.dumps({"applied": args.apply, "counts": result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
