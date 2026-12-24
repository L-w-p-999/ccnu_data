"""常驻执行器。Runtime 管理进程锁与心跳，Worker 调度任务、隔离渠道并处理失败重试。"""

import errno
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import sqlalchemy as sa

from ccnu_app.config import Settings
from ccnu_app.models import Job, Queue, Task
from ccnu_app.storage.database import mysql_lock, worker
from ccnu_app.storage.queue import executing

log = logging.getLogger(__name__)


@contextmanager
def exclusive_file(path: Path, *, busy: BaseException):
    """以操作系统非阻塞锁保护单次操作。关闭文件或进程退出时，系统自动释放锁。

    调用方选择锁文件和冲突时的异常。只在申请锁的瞬间转换冲突错误，文件打不开、
    磁盘异常和业务代码中的 OSError 都要保留原始原因，不能误报为已有进程。
    """
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                # 追加模式的文件指针可能在末尾，所有进程必须争用同一个字节。
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise busy from exc
        yield


class Runtime:
    def __init__(self, engine: sa.Engine, database: str, *, heartbeat=3, stale=60):
        self.heartbeat, self.stale = heartbeat, stale
        self.engine = engine
        self.database = database

    def status(self) -> dict:
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(worker)).first()
        if not row or not row.pid:
            return {"state": "stopped"}
        state = "running" if row.running else "stopping"
        if time.time() - row.heartbeat > self.stale:
            state = "stale"
        return {"state": state, "pid": row.pid, "heartbeat": row.heartbeat}

    def request_stop(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(worker.update().where(worker.c.id == 1).values(running=False))

    @contextmanager
    def session(self, stop: threading.Event):
        with mysql_lock(self.engine, "worker") as lock_conn:
            with self.engine.begin() as conn:
                conn.execute(worker.delete().where(worker.c.id == 1))
                conn.execute(worker.insert().values(id=1, pid=os.getpid(), heartbeat=int(time.time()), running=True))
            closing = threading.Event()

            def pulse():
                # 大型导入或远程等待可能持续数小时。心跳独占自己的连接，绝不跨线程共享事务。
                while not closing.wait(self.heartbeat):
                    # 锁连接只有心跳线程在使用。定期探活，避免长任务期间因空闲超时而失去互斥。
                    # 连接丢失后不能自动重连并假定仍持锁，停止领取后续任务。
                    if lock_conn is not None:
                        try:
                            lock_conn.exec_driver_sql("SELECT 1")
                            lock_conn.commit()
                        except sa.exc.SQLAlchemyError:
                            lock_conn.invalidate()
                            log.error("MySQL 执行器锁连接已中断，停止领取任务")
                            stop.set()
                            return
                    try:
                        with self.engine.begin() as conn:
                            result = conn.execute(worker.update().where(
                                worker.c.id == 1, worker.c.running.is_(True)
                            ).values(heartbeat=int(time.time())))
                            if not result.rowcount:
                                stop.set()
                    except sa.exc.OperationalError:
                        log.warning("数据库短暂繁忙，稍后重试心跳")

            thread = threading.Thread(target=pulse, name="kb-heartbeat", daemon=True)
            thread.start()
            try:
                yield
            finally:
                closing.set()
                thread.join()
                # 持锁连接丢失后可能已有新进程接管，不能清除新进程的心跳。
                if lock_conn is None or not lock_conn.invalidated:
                    with self.engine.begin() as conn:
                        conn.execute(worker.update().where(worker.c.id == 1, worker.c.pid == os.getpid())
                                     .values(pid=0, running=False))


class Worker:
    def __init__(self, cfg: Settings, queue: Queue, execute: Callable[[Job, Callable[[str], None]], dict]):
        self.cfg, self.queue, self.execute = cfg, queue, execute

    def process(self, job: Job) -> bool:
        def progress(stage: str):
            self.queue.progress(job, stage)
            log.info("任务 %s 进度 %s", job.id, stage)

        log.info("开始任务 %s %s，第 %d 次尝试", job.id, job.task.value, job.attempts)
        try:
            with executing(job):
                result = self.execute(job, progress)
        except (Exception, SystemExit) as exc:
            # 部分业务依赖可能以 SystemExit 结束。避免第三方异常携带请求参数或凭据进入任务记录。
            delay = None
            if job.attempts < self.cfg.max_attempts:
                delay = min(self.cfg.max_backoff_seconds, self.cfg.backoff_seconds * 2 ** (job.attempts - 1))
            # 上游建议的等待时间优先于普通指数退避。参数错误/余额不足等必须先人工修复。
            if getattr(exc, "permanent", False):
                delay = None
            elif delay is not None:
                delay = max(delay, getattr(exc, "retry_after", 0))
            error = type(exc).__name__
            if isinstance(exc, (ValueError, FileNotFoundError, RuntimeError, TimeoutError)) and "://" not in str(exc):
                error += f"：{self.cfg.redact(str(exc))[:400]}"
            self.queue.fail(job, error, delay)
            log.error("任务 %s %s，重试等待秒数 %s", job.id, error, delay)
            return False
        self.queue.finish(job, result)
        log.info("任务 %s 完成", job.id)
        return True

    def serve(self, stop: Event, *, once: bool = False) -> bool:
        self.queue.recover(self.cfg.max_attempts)
        if once:
            job = self.queue.claim()
            return self.process(job) if job else True

        # 两个采集任务各占一个槽，加工、校验、评测等互斥用例共享第三个槽。
        # 主线程始终轮询计划，不在主线程执行采集，也不把任意数量的任务预先领成 running。
        channels = {Task.WEB, Task.WECHAT}
        lanes = ({Task.WEB}, {Task.WECHAT}, set(Task) - channels)
        active = {}
        with ThreadPoolExecutor(max_workers=len(lanes), thread_name_prefix="ccnu") as pool:
            while not stop.is_set():
                for lane, future in list(active.items()):
                    if future.done():
                        del active[lane]
                        future.result()
                self.queue.schedule(self.cfg.schedules)
                if self.cfg.pipeline.auto_publish:
                    self.queue.enqueue_publications()
                for lane, allowed in enumerate(lanes):
                    if lane in active or stop.is_set():
                        continue
                    job = self.queue.claim(allowed=allowed)
                    if job:
                        active[lane] = pool.submit(self.process, job)
                if active:
                    wait(active.values(), timeout=self.cfg.poll_seconds, return_when=FIRST_COMPLETED)
                else:
                    stop.wait(self.cfg.poll_seconds)
            for future in active.values():
                future.result()
        return True
