"""持久化任务队列。事务内只做调度决策和状态更新，耗时任务在事务之外执行。"""

import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

import sqlalchemy as sa

from ccnu_app.models import Job, Schedule, Task
from .database import jobs, schedules, versions, worker, sync_state

PENDING = ("queued", "retry")
BUSY = (*PENDING, "running")


# 同一进程中的多个执行线程各自绑定领取凭据。手动恢复同 ID 后即使尝试次数重置，旧凭据仍失效。
_running = ContextVar("running_job", default=None)


@contextmanager
def executing(job):
    token = _running.set(job)
    try:
        yield
    finally:
        _running.reset(token)


def guard_write(conn):
    """与业务写入同事务锁住领取记录，接管操作只能在上一批提交后继续。"""
    # 调度线程也需校验当前连接锁，避免心跳发现断线前旧进程继续领取任务。
    lock = getattr(conn.engine, "_worker_lock", None)
    if lock and conn.scalar(sa.text("SELECT IS_USED_LOCK(:name)"), {"name": lock[0]}) != lock[1]:
        raise RuntimeError("执行器连接锁已失效")
    job = _running.get()
    if job is None:
        return
    check = sa.select(jobs.c.id).where(jobs.c.id == job.id, jobs.c.state == "running",
                                      jobs.c.claim_token == job.claim_token).with_for_update()
    if not conn.scalar(check):
        raise RuntimeError("执行权已转移，拒绝旧任务写入")


def read_state(conn, scope, name):
    raw = conn.scalar(sa.select(sync_state.c.data).where(sync_state.c.scope == scope, sync_state.c.name == name))
    return json.loads(raw) if raw else {}


def mark_received(conn, source):
    # 每个批次都先记录变更，但采集任务中途失败时不能发布一份不完整的官网语料。
    job = _running.get()
    put_state(conn, "received", source, {"generation": uuid4().hex, "incomplete": job is not None and job.task in (Task.WEB, Task.WECHAT, Task.CRAWL)})


def put_state(conn, scope, name, value):
    """调用者已在事务中锁定同一任务。同一状态只由其所属渠道写入。"""
    where = (sync_state.c.scope == scope) & (sync_state.c.name == name)
    data = json.dumps(value, ensure_ascii=False)
    due = value.get("due_at")
    if not conn.execute(sync_state.update().where(where).values(data=data, due_at=due)).rowcount:
        conn.execute(sync_state.insert().values(scope=scope, name=name, data=data, due_at=due))


class SqlQueue:
    def __init__(self, engine: sa.Engine, clock=time.time):
        self.engine = engine
        self.clock = clock

    @contextmanager
    def _write(self):
        with self.engine.begin() as conn:
            # 锁定唯一的结构标记行，确保多个提交端在短事务内串行完成查重和入队。
            conn.execute(sa.select(versions.c.version).with_for_update()).one()
            guard_write(conn)
            yield conn

    def _enqueue(self, conn, task: Task, payload: dict, now: int) -> str:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        existing = conn.scalar(sa.select(jobs.c.id).where(
            jobs.c.task == task.value, jobs.c.payload == encoded, jobs.c.state.in_(BUSY)))
        if existing:
            return existing
        job_id = uuid4().hex
        conn.execute(jobs.insert().values(id=job_id, task=task.value, payload=encoded,
                                          state="queued", created_at=now, updated_at=now, due_at=now, attempts=0))
        return job_id

    def submit(self, task: Task, payload: dict) -> str:
        with self._write() as conn:
            return self._enqueue(conn, task, payload, int(self.clock()))

    def schedule(self, configured: tuple[Schedule, ...]) -> None:
        now = int(self.clock())
        # 正常轮询绝大多数时间没有到期任务，避免反复申请写锁。
        with self.engine.connect() as conn:
            entries = {row.task: row for row in conn.execute(sa.select(schedules))}
        for spec in configured:
            row = entries.get(spec.task.value)
            if row and row.next_run > now and row.interval_seconds == spec.interval_seconds:
                continue
            with self._write() as conn:
                # 任务与下次触发时间同时提交。停机期间错过多个周期时只补一次。
                # 修改间隔只调整尚未到期的计划，不提前触发采集或付费加工。
                # 所有任务首次注册只记下次执行时间，避免启动时意外采集或调用模型。
                if row is not None and row.next_run <= now:
                    # 同一渠道仍在运行时保留一个到期信号，结束后补一次；重试已有任务时不另起一份。
                    if conn.scalar(sa.select(jobs.c.id).where(jobs.c.task == spec.task.value, jobs.c.state == "running")):
                        continue
                    self._enqueue(conn, spec.task, {}, now)
                values = dict(next_run=now + spec.interval_seconds, interval_seconds=spec.interval_seconds)
                if not row:
                    conn.execute(schedules.insert().values(task=spec.task.value, **values))
                else:
                    conn.execute(schedules.update().where(schedules.c.task == spec.task.value).values(**values))

    def enqueue_publications(self):
        # 收件批次先持久化修订号。崩溃时无需依赖内存事件，重启仍能找到未发布的渠道。
        with self.engine.connect() as conn:
            for channel in ("web", "wechat"):
                record = read_state(conn, "received", channel)
                if record.get("incomplete"):
                    continue
                received = record.get("generation")
                last = read_state(conn, "queued", channel)
                queued = last.get("generation")
                if not received or received == queued:
                    continue
                with self._write() as writer:
                    # 同渠道构建中有新数据时留给下一轮，避免正在执行的快照吞掉新变更。
                    payload = {"channel": channel}
                    busy = writer.scalar(sa.select(jobs.c.id).where(jobs.c.task == "publish",
                        jobs.c.payload == json.dumps(payload), jobs.c.state.in_(BUSY)))
                    pulling = writer.scalar(sa.select(jobs.c.id).where(jobs.c.task == channel, jobs.c.state.in_(BUSY)))
                    if not busy and not pulling:
                        self._enqueue(writer, Task.PUBLISH, payload, int(self.clock()))
                        put_state(writer, "queued", channel, {"generation": received, "at": int(self.clock())})

    def recover(self, max_attempts: int) -> None:
        # 仅由已取得独占进程锁的执行器调用。长时间 OCR 不会因某个租约过期而被重复领取。
        now = int(self.clock())
        with self._write() as conn:
            conn.execute(jobs.update().where(jobs.c.state == "running").values(
                state=sa.case((jobs.c.attempts >= max_attempts, "failed"), else_="retry"),
                due_at=now, updated_at=now, error="上次进程异常退出，保留阶段进度",
            ))

    def claim(self, job_id: str | None = None, *, allowed=None) -> Job | None:
        now = int(self.clock())
        # 旧版库可能有已移除任务的排队记录，保留历史且不让它们阻塞现有任务。
        stmt = sa.select(jobs).where(jobs.c.state.in_(PENDING), jobs.c.due_at <= now,
                                     jobs.c.task.in_([task.value for task in Task]))
        if allowed is not None:
            stmt = stmt.where(jobs.c.task.in_(allowed))
        if job_id:
            stmt = stmt.where(jobs.c.id == job_id)
        with self._write() as conn:
            # 退出请求与领取在同一写事务里判断。即便心跳线程尚未轮询，也不能再启动下一项。
            if conn.scalar(sa.select(worker.c.id).where(worker.c.pid != 0, worker.c.running.is_(False))):
                return None
            row = conn.execute(stmt.order_by(jobs.c.due_at, jobs.c.created_at, jobs.c.id).limit(1)).first()
            if not row:
                return None
            token = uuid4().hex
            result = conn.execute(jobs.update().where(
                jobs.c.id == row.id, jobs.c.state.in_(PENDING)
            ).values(state="running", claim_token=token, updated_at=now, attempts=row.attempts + 1, stage="start"))
            if result.rowcount != 1:
                return None
            return Job(row.id, Task(row.task), row.attempts + 1, row.created_at, json.loads(row.payload), token)

    def _update(self, job: Job, **values) -> None:
        with self.engine.begin() as conn:
            guard_write(conn)
            result = conn.execute(jobs.update().where(
                jobs.c.id == job.id, jobs.c.claim_token == job.claim_token, jobs.c.state == "running"
            ).values(updated_at=int(self.clock()), **values))
            if result.rowcount != 1:
                raise RuntimeError(f"任务 {job.id} 已被其他执行器处理")
            if job.task in (Task.WEB, Task.WECHAT, Task.CRAWL) and values.get("state") in ("succeeded", "partial"):
                source = Task.WEB.value if job.task == Task.CRAWL else job.task.value
                record = read_state(conn, "received", source)
                if record.pop("incomplete", False):
                    put_state(conn, "received", source, record)

    def progress(self, job: Job, stage: str) -> None:
        self._update(job, stage=stage[:80])

    def finish(self, job: Job, result: dict) -> None:
        # 跳过、部分完成和等待翻页必须对运维可见，不能与完整同步共用成功标记。
        if result.get("continue_in"):
            # 页数预算用完后沿用同一 job_id，已完成的账号无需再拉。续页不消耗错误重试次数。
            self._update(job, state="queued", stage="continuation", attempts=0, error=None,
                         due_at=int(self.clock()) + result["continue_in"], result=json.dumps(result, ensure_ascii=False))
            return
        state = "skipped" if result.get("skipped") else "partial" if result.get("partial") else "succeeded"
        self._update(job, state=state, stage="done", error=None, result=json.dumps(result, ensure_ascii=False))

    def fail(self, job: Job, error: str, delay: int | None) -> None:
        state = "failed" if delay is None else "retry"
        self._update(job, state=state, error=error[:1000], due_at=int(self.clock()) + (delay or 0))

    def retry(self, job_id: str) -> None:
        """人工修复后重试原任务，沿用原 ID 及已提交的处理进度。"""
        now = int(self.clock())
        with self._write() as conn:
            row = conn.execute(sa.select(jobs).where(jobs.c.id == job_id, jobs.c.state == "failed")).first()
            if not row:
                raise ValueError("只能重试已失败的任务")
            # 历史任务保留供审计，禁止把已下线的类型重新放回队列。
            if row.task not in {task.value for task in Task}:
                raise ValueError("该任务类型已停用")
            if conn.scalar(sa.select(jobs.c.id).where(
                    jobs.c.task == row.task, jobs.c.payload == row.payload, jobs.c.state.in_(BUSY))):
                raise ValueError("已有同类任务正在执行或等待")
            conn.execute(jobs.update().where(jobs.c.id == job_id).values(
                state="queued", attempts=0, due_at=now, updated_at=now))

    def recent(self, limit=10) -> list[dict]:
        with self.engine.connect() as conn:
            stmt = sa.select(jobs).order_by(jobs.c.updated_at.desc(), jobs.c.id).limit(limit)
            return [dict(row) for row in conn.execute(stmt).mappings()]
