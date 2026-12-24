"""覆盖历史 HTML 回补、旧版 PDF 双向关联和交付验收。"""

from mysql_case import mysql
import gzip
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.evaluation import verification
from ccnu_app.services import pipeline
from ccnu_app.collectors.website.access import Response
from ccnu_app.collectors.website.parse import parse_article
from ccnu_app.collectors.website.storage import Store


def _archive_article(store, url, title, body, old_status):
    """保存旧版采集曾拒绝写入正文表的真实 HTML。"""
    html = f"<title>{title}</title><article><h1>{title}</h1><p>{body}</p></article>"
    response = Response(200, "text/html", html.encode())
    store.capture_article(url, None, response, parse_article(html, url), "图书馆", 1, problem=old_status)


class ParentRelationsTests(unittest.TestCase):
    def test_pipeline_recovers_archived_short_page_and_legacy_pdf_parent(self):
        origin = "https://lib.ccnu.edu.cn"
        short_url = origin + "/info/1001/1001.htm"
        parent_url = origin + "/info/1001/1002.htm"
        pdf_url = origin + "/files/notice.pdf"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = mysql(self)
            with closing(Store(engine)) as store:
                _archive_article(store, short_url, "图书馆开放安排", "图书馆本周五闭馆。", "正文重复或不足")
                _archive_article(store, parent_url, "研修室使用通知", "", "正文为内嵌 PDF")
                # 旧版 PDF 表本身携带父 URL，覆盖缺少现代 attachment_links 记录的情况。
                with store.db:
                    store.db.execute("INSERT INTO pdf_documents VALUES (%s, %s, %s, %s, %s, %s, %s, %s)", (
                        pdf_url, parent_url, "研修室使用通知", "2026-11-26", "开放时间为每日上午八点到晚间九点。",
                        "图书馆", "pdf-hash", b"original",
                    ))

            cfg = pipeline.PipelineConfig(
                engine=engine, export_root=root / "exports",
                reports_mirror_dir=None, m2_backend="skip",
                as_of="2026-11-26", min_m2_coverage_pct=0,
            )
            result = pipeline.run_pipeline(cfg, run_id="test-parents")
            verify = result["stages"]["m3"]["verify_report"]
            self.assertTrue(verify["ok"])
            self.assertEqual(1, verify["reference_parents"])
            self.assertFalse(any(verify["attachment_relations"].values()))

            delivery = root / "exports" / "test-parents" / "05_delivery"
            documents = delivery / "documents.jsonl.gz"
            with gzip.open(documents, "rt", encoding="utf-8") as file:
                docs = {doc["url"]: doc for doc in map(json.loads, file)}
            parent, attachment = docs[parent_url], docs[pdf_url]
            self.assertEqual("研修室使用通知", parent["title_clean"])
            self.assertFalse(parent["retrieval_enabled"])
            self.assertEqual(parent["doc_id"], attachment["parent_doc_id"])
            self.assertEqual(attachment["doc_id"], parent["attachments"][0]["attachment_doc_id"])
            with gzip.open(delivery / "chunks.jsonl.gz", "rt", encoding="utf-8") as file:
                chunks = {chunk["doc_id"]: chunk for chunk in map(json.loads, file)}
            self.assertIn(docs[short_url]["doc_id"], chunks)
            self.assertNotIn(parent["doc_id"], chunks)
            self.assertEqual(parent["doc_id"], chunks[attachment["doc_id"]]["parent_doc_id"])

            # 清单无需关系版本开关。即使重算了文件摘要，验收也必须识别断链。
            manifest = json.loads((delivery / "kb_catalog/kb_manifest.json").read_text("utf-8"))
            self.assertNotIn("attachment_relations_version", manifest)
            attachment["parent_doc_id"] = ""
            with gzip.open(documents, "wt", encoding="utf-8") as file:
                for doc in docs.values():
                    file.write(json.dumps(doc, ensure_ascii=False) + "\n")
            verification.write_checksums(delivery)
            broken = verification.verify_delivery(delivery, strict=False)
            self.assertFalse(broken["ok"])
            self.assertEqual(1, broken["attachment_relations"]["missing"])
