"""小型官网库跑通真实加工链，只替换远程模型，确保测试可离线、无计费地运行。"""

from mysql_case import mysql, URL
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import yaml
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_ccnu_kb_pipeline import _create_mini_mysql, _FakeCloudClient
from ccnu_app.processing import bailian
from ccnu_app.services import pipeline
from ccnu_app.app import Application
from ccnu_app.config import Settings
from ccnu_app.models import Task
from ccnu_app.storage.cache import SqlCache
from ccnu_app.storage.database import artifacts, documents


class AppPipelineTests(unittest.TestCase):
    def test_polling_is_bounded_even_if_remote_never_finishes(self):
        pending = {"jobs": [{"file": "part-1", "status": "running"}]}
        with patch.object(bailian, "refresh_batch_status", return_value=pending), self.assertRaises(TimeoutError):
            bailian.wait_and_download_results(None, Path("."), timeout_seconds=0)
        with patch.object(pipeline, "crawl_in_progress", return_value=True), self.assertRaises(TimeoutError):
            pipeline.wait_for_active_crawler(work_dir=Path("web"), timeout_seconds=0)

    def test_mysql_pipeline(self):
        engine = mysql(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        _create_mini_mysql(engine)
        config = root / "config.yaml"
        params = {
            "web_work_dir": str(root / "web"),
            "export_root": str(root / "exports"),
            "reports_mirror_dir": None, "as_of": "2026-11-26", "m2_batch_threshold": 100,
            "eval_target_cases": 12, "enable_attachment_rescue": True,
            "dashscope_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "ocr_model": "mock-ocr",
            "max_chunk_chars": 450,
        }
        application = {"database": URL, "outputs": str(root / "outputs"), "batch_size": 30,
                       "schedules": {"verify": 3600}, "heartbeat_seconds": 1, "poll_seconds": 1}
        payload = {"application": application, "pipeline": params, "secrets": {"DASHSCOPE_API_KEY": "mock-secret"}}
        config.write_text(yaml.safe_dump(payload), encoding="utf-8")
        app = Application(Settings.load(config))
        self.addCleanup(app.close)
        self.assertEqual("mysql", app.engine.dialect.name)
        with app.runtime.session(Event()):
            with self.assertRaisesRegex(RuntimeError, "已有执行器"), app.runtime.session(Event()):
                self.fail("应用库同时启动了两个执行器")
            with ThreadPoolExecutor(max_workers=4) as pool:
                ids = list(pool.map(lambda _: app.queue.submit(Task.BUILD, {}), range(8)))
            self.assertEqual(1, len(set(ids)))
        from ccnu_app.models import Source
        client = _FakeCloudClient()
        # 两次增量加工、显式评测和验收。只有首次加工会调用模拟模型。
        with patch.object(bailian, "BailianChatClient", return_value=client):
            worker = app.worker()
            for task in (Task.BUILD, Task.BUILD, Task.BENCHMARK, Task.VERIFY):
                job = app.queue.claim(app.queue.submit(task, {}))
                self.assertTrue(worker.process(job), app.queue.recent())
                self.assertEqual(7, client.calls)
            self.check_scheduled_verify(app)
            with app.engine.connect() as conn:
                doc_id = conn.scalar(documents.select().with_only_columns(documents.c.doc_id).limit(1))
            self.assertEqual(doc_id, app.library.document(Source.WEB, doc_id)["doc_id"])
            # 直接核对 MySQL 实时覆盖、非 BMP 中文和大小写敏感的主键。
            ocr = SqlCache(app.engine, "ocr", 2)
            with ocr.writer() as writer:
                for key, value in (("Case", "旧值"), ("Case", "新值𠀀"), ("case", "区分大小写")):
                    writer.write({"sha256": key, "text": value, "needs_ocr": False})
            self.assertEqual(2, ocr.count())
            self.assertEqual({"Case": "新值𠀀", "case": "区分大小写"},
                             {row["sha256"]: row["text"] for row in ocr.records()})
            self.assertEqual(7, SqlCache(app.engine, "m2", 3).count())
            self.assertFalse((root / "exports").exists())
            self.assertFalse(list((root / "outputs").glob("batch-*")))
            with app.engine.connect() as conn:
                names = set(conn.scalars(artifacts.select().with_only_columns(artifacts.c.name)))
            self.assertIn("eval_fixed/golden_benchmark.jsonl", names)

    def check_scheduled_verify(self, app):
        # 验收首次调度只登记下一次时间，模拟到期后检查常驻执行、心跳和正常停止。
        app.queue.schedule(app.settings.schedules)
        with app.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE schedules SET next_run=0 WHERE task='verify'")
        stop = Event()
        with app.runtime.session(stop), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(app.worker().serve, stop)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    records = [r for r in app.queue.recent() if r["task"] == "verify" and r["state"] == "succeeded"]
                    if len(records) == 2:
                        self.assertTrue(all(json.loads(row["result"])["web"]["documents"] for row in records))
                        break
                    time.sleep(0.1)
                else:
                    self.fail("定时任务没有完成")
                app.runtime.request_stop()
                self.assertTrue(future.result(timeout=10))
            finally:
                stop.set()
        self.assertEqual("stopped", app.runtime.status()["state"])
        self.assertEqual("mysql", app.status(1)["storage"]["backend"])
