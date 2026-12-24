"""采集检查点与付费调用台账。原文、任务、游标和费用均保存在同一个应用库。"""

import hashlib
import json
import time
from datetime import datetime, timezone, timedelta
from uuid import uuid4

import sqlalchemy as sa

from . import database as db
from .queue import guard_write, put_state, read_state


class RequestBlocked(RuntimeError):
    """全局冷却时间也落库，重启或手工执行不能绕过服务端限流。"""

    def __init__(self, message, seconds=0):
        super().__init__(message)
        self.retry_after = seconds
        self.permanent = not seconds


class SqlSync:
    def __init__(self, engine, daily, monthly):
        self.engine, self.daily, self.monthly = engine, daily, monthly

    def get(self, scope, name):
        with self.engine.connect() as conn:
            return read_state(conn, scope, name)

    def put(self, scope, name, data):
        with self.engine.begin() as conn:
            guard_write(conn)
            put_state(conn, scope, name, data)

    def due(self, scope, now, limit=5):
        """待复查文章按上次检查时间轮转，避免从第一页滚走的文章永远不再复核。"""
        table = db.sync_state
        with self.engine.connect() as conn:
            # 时间在状态名之外独立索引，账号只读取已到期的少量行。
            return list(conn.execute(sa.select(table.c.name, table.c.data).where(
                table.c.scope == scope, table.c.due_at > 0, table.c.due_at <= now
            ).order_by(table.c.due_at, table.c.name).limit(limit)))

    @staticmethod
    def _usage(conn, now):
        t = db.api_calls
        day = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        month = day.replace(day=1)
        daily, monthly, pending = conn.execute(sa.select(
            sa.func.sum(sa.case((t.c.created_at >= int(day.timestamp()), t.c.cents), else_=0)),
            sa.func.sum(t.c.cents),
            sa.func.sum(sa.case((t.c.state.in_(("pending", "unknown")), 1), else_=0))
        ).where(t.c.created_at >= int(month.timestamp()))).one()
        return {"day_cents": int(daily or 0), "month_cents": int(monthly or 0), "unsettled": int(pending or 0)}

    def usage(self):
        with self.engine.connect() as conn:
            return self._usage(conn, int(time.time()))

    def reserve(self, operation, endpoint, params):
        """发送前先提交两美分预占。同一业务动作的重试沿用原请求键，参数变化必须另建请求。"""
        op = hashlib.sha256(json.dumps([operation, endpoint, params], sort_keys=True).encode()).hexdigest()
        now = int(time.time())
        t = db.api_calls
        with self.engine.begin() as conn:
            # 与队列恢复保持相同加锁顺序，先锁定预算，再校验领取凭据。
            conn.execute(sa.select(db.versions).with_for_update())
            guard_write(conn)
            pause = read_state(conn, "datax", "pause").get("until", 0)
            if pause > now:
                raise RequestBlocked("公众号接口处于冷却期", pause - now)
            prior = conn.execute(sa.select(t).where(t.c.operation == op, t.c.state != "free")
                                 .order_by(t.c.created_at.desc()).limit(1)).first()
            if prior:
                if now - prior.created_at < 23 * 3600 and prior.state != "free":
                    return prior.id
                if prior.state in ("pending", "unknown"):
                    raise RequestBlocked("上次请求结算未确认且已超出安全重放时间，请先对账")
            usage = self._usage(conn, now)
            day = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            if usage["month_cents"] + 2 > self.monthly:
                reset = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
                raise RequestBlocked("公众号月预算已用完", int(reset.timestamp()) - now)
            if usage["day_cents"] + 2 > self.daily:
                raise RequestBlocked("公众号日预算已用完", int(day.timestamp()) + 86400 - now)
            key = uuid4().hex
            conn.execute(t.insert().values(id=key, operation=op, endpoint=endpoint, created_at=now,
                                           state="pending", cents=2))
            return key

    def settle(self, key, state, cents, request_id, cooldown=0):
        # 失锁后不再推进结算状态，下一执行器仍可凭预占记录安全重放原请求。
        with self.engine.begin() as conn:
            guard_write(conn)
            t = db.api_calls
            conn.execute(t.update().where(t.c.id == key, t.c.state != "billed").values(
                state=state, cents=cents, request_id=str(request_id or "")[:160]))
            if cooldown:
                put_state(conn, "datax", "pause", {"until": int(time.time()) + cooldown})
