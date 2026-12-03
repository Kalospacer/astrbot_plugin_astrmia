"""AstrMia 闹钟的数据库记录及 AstrBot 原生定时任务接入。"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from astrbot.core.agent.runtime import AgentPermissions
from astrbot.core.cron.manager import CronJobSchedulingError

from .store import parse_umo


class MiaAlarms:
    def __init__(self, store, context, tz_name) -> None:
        self.store = store
        self.context = context
        self.tz_name = tz_name

    def restore_interrupted(self) -> None:
        """冷启动把未结算的单次钟记为中断；周期钟仅等下一次，不重放旧轮。"""
        with self.store.transaction() as db:
            db.execute(
                "UPDATE mia_alarms SET state=CASE WHEN run_at!='' THEN 'interrupted' ELSE 'scheduled' END, "
                "outcome='interrupted' WHERE state='running'"
            )

    def lookup(self, job_id: str, umo: str):
        with self.store.transaction() as db:
            return db.execute(
                "SELECT * FROM mia_alarms WHERE job_id=? AND target_umo=?",
                (job_id, umo),
            ).fetchone()

    def claim(self, job_id: str, umo: str):
        """原子的状态变更；一次性闹钟被重复投递时只认领一次。"""
        with self.store.transaction() as db:
            return db.execute(
                "UPDATE mia_alarms SET state='running', delivery='' "
                "WHERE job_id=? AND target_umo=? AND state='scheduled' RETURNING *",
                (job_id, umo),
            ).fetchone()

    def settle(self, job_id: str, outcome: str) -> None:
        with self.store.transaction() as db:
            db.execute(
                "UPDATE mia_alarms SET state=CASE WHEN run_at!='' THEN ? ELSE 'scheduled' END, outcome=? "
                "WHERE job_id=? AND state='running'",
                (outcome, outcome, job_id),
            )

    def record_delivery(self, job_id: str, outcome: str) -> None:
        with self.store.transaction() as db:
            db.execute(
                "UPDATE mia_alarms SET delivery=? WHERE job_id=? AND state='running'",
                (outcome, job_id),
            )

    def _time(self, value: str) -> datetime | None:
        if not value:
            return None
        tz = ZoneInfo(self.tz_name())
        when = datetime.fromisoformat(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=tz)
        if when <= datetime.now(tz):
            raise ValueError("闹钟时间须晚于现在")
        return when

    async def _schedule(
        self,
        target: str,
        creator: str,
        note: str,
        when: datetime | None,
        cron: str,
        former_id: int | None = None,
    ) -> int:
        manager = self.context.cron_manager
        job = await manager.add_active_job(
            name="AstrMia 闹钟",
            cron_expression=cron or None,
            payload={"session": target, "sender_id": creator, "origin": "tool"},
            run_once=when is not None,
            run_at=when,
            timezone=self.tz_name(),
            enabled=False,
        )
        run_at = when.isoformat() if when else ""
        # 先保存任务标识，再允许宿主派发。
        with self.store.transaction() as db:
            if former_id is None:
                row = db.execute(
                    "INSERT INTO mia_alarms(job_id,target_umo,creator,note,run_at,cron) VALUES(?,?,?,?,?,?)",
                    (job.job_id, target, creator, note, run_at, cron),
                )
                alarm_id = int(row.lastrowid)
            else:
                alarm_id = former_id
                db.execute(
                    "UPDATE mia_alarms SET job_id=?, note=?, run_at=?, cron=?, state='scheduled' WHERE id=?",
                    (job.job_id, note, run_at, cron, alarm_id),
                )
        try:
            if await manager.update_job(job.job_id, enabled=True) is None:
                raise RuntimeError("原生任务记录不存在")
        except Exception:
            with self.store.transaction() as db:
                db.execute(
                    "UPDATE mia_alarms SET state='failed', outcome='注册失败' WHERE id=?",
                    (alarm_id,),
                )
            await manager.delete_job(job.job_id)
            raise
        return alarm_id

    async def execute(
        self,
        event: Any,
        action: str,
        alarm_id: int = 0,
        target_type: str = "current",
        target_id: str = "",
        run_at: str | None = None,
        cron_expression: str | None = None,
        background: str = "",
        purpose: str = "",
        how: str = "",
    ) -> str:
        source = event.unified_msg_origin
        owner = (
            parse_umo(event.unified_msg_origin)[1] == "FriendMessage"
            and AgentPermissions.from_event(event).is_admin
        )
        creator = str(event.get_sender_id())
        manager = self.context.cron_manager
        with self.store.transaction() as db:
            existing = db.execute(
                "SELECT * FROM mia_alarms WHERE id=?", (alarm_id,)
            ).fetchone()
            if action == "list":
                rows = db.execute(
                    "SELECT * FROM mia_alarms ORDER BY id DESC"
                ).fetchall()
                return (
                    "\n".join(
                        f"#{r['id']} {r['target_umo']} {r['run_at'] or r['cron']} {r['state']} {r['outcome']} {r['delivery']}"
                        for r in rows
                        if owner
                        or r["target_umo"] == source
                        and r["creator"] == creator
                    )
                    or "没有可见的闹钟"
                )
        if action not in ("create", "edit", "cancel"):
            return "操作须为 create、list、edit 或 cancel"
        if action != "create" and (
            existing is None
            or not owner
            and (existing["target_umo"] != source or existing["creator"] != creator)
        ):
            return "闹钟不存在或不可管理"
        try:
            if action == "cancel":
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE mia_alarms SET state='cancelled' WHERE id=?",
                        (alarm_id,),
                    )
                if existing["job_id"]:
                    await manager.update_job(existing["job_id"], enabled=False)
                return f"已取消闹钟 #{alarm_id}"
            if action == "edit":
                if existing["state"] not in ("scheduled", "imported", "failed"):
                    return "只能改期未完成的闹钟"
                target = existing["target_umo"]
                creator = existing["creator"]
            elif target_type == "current":
                target = source
            elif (
                owner and target_type in ("group", "private") and target_id.isdecimal()
            ):
                platform = parse_umo(source)[0]
                message_type = (
                    "GroupMessage" if target_type == "group" else "FriendMessage"
                )
                target = f"{platform}:{message_type}:{target_id}"
            else:
                return "跨会话设钟须在管理员私聊中指定群号或 QQ 号"
            if action == "edit" and run_at is None and cron_expression is None:
                run_at, cron_expression = existing["run_at"], existing["cron"]
            cron = (cron_expression or "").strip()
            when = self._time(run_at or "")
            if bool(when) == bool(cron):
                return "请只填写执行时间或周期表达式中的一种"
            fields = (background.strip(), purpose.strip(), how.strip())
            if all(fields):
                note = "\n".join(
                    f"{k}：{v}" for k, v in zip(("背景", "目的", "做法"), fields)
                )
            elif action == "edit" and not any(fields):
                note = existing["note"]
            else:
                return "背景、目的和做法都需要填写"
            if action == "edit" and existing["job_id"]:
                # 同一个原生任务改期，验证失败时保留旧计划。
                payload = {"session": target, "sender_id": creator, "origin": "tool"}
                if when:
                    payload["run_at"] = when.isoformat()
                job = await manager.update_job(
                    existing["job_id"],
                    cron_expression=cron or None,
                    payload=payload,
                    run_once=when is not None,
                    enabled=True,
                )
                if job is None:
                    return "原生任务已不存在，请重新设钟"
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE mia_alarms SET note=?,run_at=?,cron=?,state='scheduled' WHERE id=?",
                        (note, when.isoformat() if when else "", cron, alarm_id),
                    )
                return f"已修改闹钟 #{alarm_id}"
            created = await self._schedule(
                target,
                creator,
                note,
                when,
                cron,
                alarm_id if action == "edit" else None,
            )
            return f"已设置闹钟 #{created}"
        except (ValueError, CronJobSchedulingError) as exc:
            return str(exc)
