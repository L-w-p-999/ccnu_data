"""应用组装与进程生命周期。仅本模块知道一个完整用例需要哪些基础设施实现。"""

import json
import logging
import signal
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from threading import Event

from sqlalchemy.exc import OperationalError

from ccnu_app.config import Settings
from ccnu_app.core.runtime import Runtime, Worker
from ccnu_app.models import Task
from ccnu_app.services.knowledge import ChannelPull, KnowledgeService
from ccnu_app.storage.cache import SqlCache
from ccnu_app.storage.database import disk_info, open_database
from ccnu_app.storage.queue import SqlQueue
from ccnu_app.storage.repository import SqlArticles, SqlLibrary
from ccnu_app.storage.sync import SqlSync

log = logging.getLogger(__name__)


@contextmanager
def _logging(settings: Settings):
    # MySQL 连接地址不对应本地文件，日志仍按应用输出目录单独轮转。
    directory = settings.outputs / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    # 只有持有执行器锁的进程轮转日志，避免 Windows 上多个进程同时重命名日志文件。
    logger = logging.getLogger("ccnu_app")
    old_level = logger.level
    logger.setLevel(logging.INFO)
    outputs = (RotatingFileHandler(directory / "worker.log", maxBytes=settings.log_size_mib * 1024**2,
                                   backupCount=settings.log_backups,
                                   encoding="utf-8"), logging.StreamHandler())
    for output in outputs:
        output.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(output)
    try:
        yield
    finally:
        for output in outputs:
            logger.removeHandler(output)
            output.close()
        logger.setLevel(old_level)


@contextmanager
def _shutdown_signals(stop: Event):
    """信号处理函数只发出停止请求。数据库事务与正在进行的工作由正常流程负责收尾。"""
    old = {sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


class Application:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.engine = open_database(settings)
        self.settings.pipeline.engine = self.engine
        self.queue = SqlQueue(self.engine)
        self.library = SqlLibrary(self.engine)
        self.articles = SqlArticles(self.engine)
        self.sync = SqlSync(self.engine, settings.pipeline.wechat_daily_cents, settings.pipeline.wechat_monthly_cents)
        self.runtime = Runtime(self.engine, settings.database, heartbeat=settings.heartbeat_seconds,
                               stale=settings.stale_seconds)

    def close(self):
        self.engine.dispose()

    def status(self, limit: int) -> dict:
        jobs = self.queue.recent(limit)
        for job in jobs:
            for key in ("payload", "result"):
                if job[key]:
                    job[key] = json.loads(job[key])
        return {"worker": self.runtime.status(), "database": self.settings.database,
                "storage": disk_info(self.engine),
                "channel_articles": self.articles.counts(), "wechat_usage": self.sync.usage(),
                "knowledge": self.library.counts(),
                "cache": {kind: SqlCache(self.engine, kind, self.settings.batch_size).count()
                          for kind in ("m2", "ocr")}, "jobs": jobs}

    def worker(self) -> Worker:
        # 所有持久化依赖集中在组装位置，业务用例无需创建连接或持有 SQLAlchemy 引擎。
        # 只有组装层需要知道两个渠道的具体实现，业务服务统一调用 pull，不按站点类型分支。
        from ccnu_app.collectors.website.service import WebsiteChannel
        from ccnu_app.collectors.wechat import WechatChannel

        cfg = self.settings.pipeline
        pulls = ChannelPull(self.articles, [
            WebsiteChannel(self.engine, cfg.web_work_dir, cfg.web_sources, cfg.limits, cfg.crawl_workers,
                           cfg.crawl_batch_size, cfg.crawl_interval_seconds, self.settings.batch_size),
            WechatChannel(cfg.wechat_sources, cfg.wechat_pages_per_account, self.settings.wechat_key(),
                          self.sync, cfg.wechat_recheck_hours, tuple(cfg.wechat_tabs)),
        ])
        service = KnowledgeService(self.settings, self.library, pulls)
        return Worker(self.settings, self.queue, service.execute)

    def run(self, task: Task | None, *, once=False) -> bool:
        stop = Event()
        with _shutdown_signals(stop), self.runtime.session(stop), _logging(self.settings):
            worker = self.worker()
            if task is not None:
                # 同步命令仅执行指定任务，不抢跑队列中其他等待执行的采集或云端工作。
                self.queue.recover(self.settings.max_attempts)
                job_id = self.queue.submit(task, {})
                job = self.queue.claim(job_id)
                if not job:
                    raise RuntimeError(f"任务 {job_id} 正在等待下次重试，请查看 status")
                return worker.process(job)

            log.info("执行器启动，共有 %d 项周期配置", len(self.settings.schedules))
            while not stop.is_set():
                try:
                    return worker.serve(stop, once=once)
                except OperationalError:
                    # 连接中断或写锁超时可能导致完成状态未提交。等连接恢复后再按原任务恢复。
                    if once:
                        raise
                    log.warning("应用库暂时不可用，等待恢复")
                    stop.wait(max(5, self.settings.poll_seconds))
            return True
