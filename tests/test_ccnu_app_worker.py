"""队列和执行器使用隔离的 MySQL 数据库，时钟可控，不需等待数小时验证调度与退避。"""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from mysql_case import PASSWORD, URL, mysql

from ccnu_app.config import Settings
from ccnu_app.core.runtime import Runtime, Worker
from ccnu_app.models import Schedule, Task
from ccnu_app.storage.database import mysql_lock, open_database
from ccnu_app.storage.queue import SqlQueue


class QueueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = Settings(URL, self.root / "config.yaml", self.root, mysql_password=PASSWORD)
        self.engine = mysql(self)
        self.addCleanup(self.engine.dispose)
        self.now = 100
        self.queue = SqlQueue(self.engine, lambda: self.now)

    def test_schedule_dedup_restart_and_missed_intervals(self):
        scheduled = (Schedule(Task.WEB, 10), Schedule(Task.VERIFY, 30))
        self.queue.schedule(scheduled)
        self.assertIsNone(self.queue.claim())
        self.now += 10
        self.queue.schedule(scheduled)
        job = self.queue.claim()
        self.assertEqual(Task.WEB, job.task)
        self.assertEqual(job.id, self.queue.submit(Task.WEB, {}))
        self.queue.finish(job, {})
        self.engine.dispose()
        # 单独重建队列模拟重启，已持久化的下一触发时间应被复用。
        queue = SqlQueue(self.engine, lambda: self.now)
        queue.schedule(scheduled)
        self.assertIsNone(queue.claim())
        self.now += 600
        queue.schedule(scheduled)
        queue.schedule(scheduled)
        self.assertEqual({Task.WEB, Task.VERIFY}, {queue.claim().task, queue.claim().task})
        self.assertIsNone(queue.claim())

    def test_retired_tasks_do_not_block_or_reenter_the_queue(self):
        # 用已经停用的任务名模拟残留记录。队列应跳过它，并正常领取后续在用的任务。
        retired = self.queue.submit(Task.WEB, {})
        with self.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE jobs SET task='retired' WHERE id=%s", (retired,))
        current = self.queue.submit(Task.VERIFY, {})
        self.assertIsNone(self.queue.claim(retired))
        self.assertEqual(current, self.queue.claim().id)
        with self.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE jobs SET state='failed' WHERE id=%s", (retired,))
        with self.assertRaisesRegex(ValueError, "已停用"):
            self.queue.retry(retired)

    def test_interrupted_schema_setup_can_resume(self):
        # 只在隔离测试库模拟建表已隐式提交、结构标记尚未写入的断点。
        with self.engine.begin() as conn:
            conn.exec_driver_sql("DELETE FROM schema_versions")
        reopened = open_database(self.cfg)
        self.addCleanup(reopened.dispose)
        with reopened.connect() as conn:
            self.assertEqual(1, conn.exec_driver_sql("SELECT COUNT(*) FROM schema_versions").scalar_one())
            conn.exec_driver_sql("SELECT 1 FROM current_attachments LIMIT 1")

    def test_changing_interval_does_not_start_a_build(self):
        self.queue.schedule((Schedule(Task.BUILD, 60),))
        self.now += 1
        self.queue.schedule((Schedule(Task.BUILD, 120),))
        self.assertIsNone(self.queue.claim())
        self.now += 120
        self.queue.schedule((Schedule(Task.BUILD, 120),))
        self.assertEqual(Task.BUILD, self.queue.claim().task)

    def test_concurrent_submission_and_exclusive_runtime(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(lambda _: self.queue.submit(Task.WEB, {}), range(12)))
        self.assertEqual(1, len(set(ids)))
        runtime = Runtime(self.engine, self.cfg.database)
        with runtime.session(Event()):
            self.assertEqual("running", runtime.status()["state"])
            with self.assertRaises(RuntimeError), mysql_lock(self.engine, "worker"):
                self.fail("第二个执行器不应取得锁")
            runtime.request_stop()
            self.assertEqual("stopping", runtime.status()["state"])
            self.assertIsNone(self.queue.claim())
        self.assertEqual("stopped", runtime.status()["state"])
        with mysql_lock(self.engine, "worker"):
            self.assertEqual(ids[0], self.queue.claim().id)

    def test_service_error_cannot_copy_secrets_to_logs_or_queue(self):
        # 模拟供应商将请求信息拼进错误消息，确保任务历史和错误日志同时脱敏。
        self.cfg.mysql_password = "fake-private-value"
        def fail(job, progress):
            raise RuntimeError("拒绝请求 fake-private-value")

        job = self.queue.claim(self.queue.submit(Task.WEB, {}))
        with self.assertLogs("ccnu_app", level="ERROR") as logs:
            self.assertFalse(Worker(self.cfg, self.queue, fail).process(job))
        self.assertNotIn("fake-private-value", str(logs.output))
        self.assertIn("拒绝请求 ***", self.queue.recent()[0]["error"])

    def test_bounded_retry_and_worker_keeps_going(self):
        def run(job, progress):
            progress("snapshot")
            if job.task == Task.BUILD:
                raise SystemExit("异常终止")
            return {"ok": True}

        worker = Worker(self.cfg, self.queue, run)
        job_id = self.queue.submit(Task.BUILD, {})
        with self.assertLogs("ccnu_app", level="ERROR"):
            for attempt, wait in ((1, 30), (2, 60), (3, 0)):
                job = self.queue.claim()
                self.assertEqual((attempt, job_id), (job.attempts, job.id))
                self.assertFalse(worker.process(job))
                self.assertIsNone(self.queue.claim())
                self.now += wait
        row = self.queue.recent()[0]
        self.assertEqual(("failed", "snapshot"), (row["state"], row["stage"]))
        self.queue.submit(Task.VERIFY, {})
        self.assertTrue(worker.serve(Event(), once=True))
        self.queue.retry(job_id)
        self.assertEqual(1, self.queue.claim().attempts)

    def test_abnormal_exit_recovers_original_id_and_honors_limit(self):
        job_id = self.queue.submit(Task.BUILD, {})
        self.queue.claim()
        self.queue.recover(2)
        job = self.queue.claim()
        self.assertEqual((job_id, 2), (job.id, job.attempts))
        self.queue.recover(2)
        self.assertIsNone(self.queue.claim())
        self.assertEqual("failed", self.queue.recent()[0]["state"])

    def test_schema_can_be_compiled_for_mysql(self):
        # 离线检查列类型、字符集和事务引擎。真实连接与并发用例见应用流水线测试。
        from sqlalchemy.dialects.mysql import dialect
        from sqlalchemy.schema import CreateTable

        from ccnu_app.storage.database import metadata

        ddl = [str(CreateTable(table).compile(dialect=dialect())) for table in metadata.sorted_tables]
        self.assertTrue(any("LONGTEXT" in statement for statement in ddl))
        self.assertTrue(all("ENGINE=InnoDB" in sql and "utf8mb4_bin" in sql for sql in ddl))
