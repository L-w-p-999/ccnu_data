"""用本地生成的扫描件验证 OCR 缓存恢复和 M1 附件版本选择，不调用实际服务。"""

from mysql_case import mysql
from ccnu_app.storage.web import WebDB
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.processing import attachment_rescue as rescue, builder
from ccnu_app.processing.ocr import should_process
from ccnu_app.storage.cache import SqlCache


class OCRDecisionTests(unittest.TestCase):
    def test_explicit_status_controls_automatic_retries(self):
        # 同样的提取方式可以对应不同的分页状态，是否补页只看显式标记。
        complete = {"method": "empty", "body": "", "needs_ocr": False}
        partial = {"method": "pdf", "body": "第一页", "needs_ocr": True}
        self.assertFalse(should_process(complete, enabled=True, retry_failed=False))
        self.assertTrue(should_process(complete, enabled=False, retry_failed=True))
        self.assertFalse(should_process(partial, enabled=False, retry_failed=True))
        self.assertTrue(should_process(partial, enabled=True, retry_failed=False))
        # 处理异常可能发生在本地解析阶段，即使关闭云端识别也要允许重试。
        self.assertTrue(should_process(dict(partial, error="解析中断"), enabled=False, retry_failed=False))


class RescueRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = mysql(self)
        self.cache = SqlCache(self.db, "ocr", 10)
        con = WebDB(self.db)
        self.addCleanup(con.close)
        # 两页图形不同，确保成功页与失败页的缓存键彼此独立。
        with pymupdf.open() as pdf:
            for size in (20, 60):
                page = pdf.new_page(width=140, height=140)
                page.draw_rect((10, 10, size, size), fill=(0, 0, 0))
            con.execute("INSERT INTO attachment_originals VALUES ('v2', 0, %s)", (pdf.tobytes(),))
        con.executemany("REPLACE INTO web_attachments VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", [
            ("ATT-1", 1, "https://a/page", "https://a/a.pdf", "v1", "pdf", "2025", "local", "project",
             "可读", "", "上一版本", "通知"),
            ("ATT-1", 2, "https://a/page", "https://a/a.pdf", "v2", "pdf", "2026", "local", "project",
             "扫描件", "", None, "通知"),
        ])

    def test_missing_original_records_status_and_skips_after_reconnect(self):
        # 关闭连接池后从数据库重新读取，验证空结果也能在下一次运行时复用。
        with self.db.begin() as conn:
            conn.exec_driver_sql("DELETE FROM attachment_originals WHERE sha256='v2'")
        rescue.run_attachment_rescue(self.db, self.cache, enable_ocr=False)
        self.db.dispose()
        record = rescue.load_rescued_cache(self.cache)["v2"]
        self.assertEqual("missing_blob", record["method"])
        self.assertIs(record["needs_ocr"], False)
        repeated = rescue.run_attachment_rescue(self.db, self.cache, enable_ocr=False)
        self.assertEqual(0, repeated["processed_now"])

    def test_ocr_enabled_after_disabled_retries_only_failed_pages(self):
        rescue.run_attachment_rescue(self.db, self.cache, enable_ocr=False)
        with patch.object(rescue.DashScopeOCRClient, "ocr_jpeg",
                          side_effect=["第一页", TimeoutError("模拟第二页超时"), "第二页"]) as ocr:
            def run():
                return rescue.run_attachment_rescue(self.db, self.cache, api_key="mock", page_workers=1)
            self.assertEqual(1, run()["processed_now"])
            self.assertTrue(rescue.load_rescued_cache(self.cache)["v2"]["needs_ocr"])
            self.assertEqual(1, run()["processed_now"])
            self.assertEqual(0, run()["processed_now"])
            self.assertEqual(3, ocr.call_count)
        record = rescue.load_rescued_cache(self.cache)["v2"]
        self.assertIn("第一页", record["body"])
        self.assertIn("第二页", record["body"])
        self.assertFalse(record["needs_ocr"])

    def test_latest_rescued_version_replaces_older_readable_copy(self):
        def extract():
            data = builder._load_source_data(self.db, {}, [], "2026-11-26", ocr_cache=self.cache)
            self.assertEqual(1, len(data["readable_attachments"]))
            return data["readable_attachments"][0]
        # 已替换的旧原件不能继续出现在当前检索结果中。
        data = builder._load_source_data(self.db, {}, [], "2026-11-26", ocr_cache=self.cache)
        self.assertEqual([], data["readable_attachments"])
        record = {"sha256": "v2", "body": "新版内容", "needs_ocr": False}
        with self.cache.writer() as writer:
            writer.write(record)
        selected = extract()
        self.assertEqual((2, "新版内容", "project"), (selected["version"], selected["body"], selected["visibility"]))
