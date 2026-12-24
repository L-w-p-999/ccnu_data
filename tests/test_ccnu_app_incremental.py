"""验证 MySQL 增量加工、事务回滚和并发修订。"""

import unittest
from dataclasses import replace

import sqlalchemy as sa

from mysql_case import mysql
from ccnu_app.storage.cache import SqlCache
from ccnu_app.storage.web import reader
from ccnu_app.storage.repository import SqlArticles, SqlLibrary
from ccnu_app.models import Source, Article


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.engine = mysql(self)
        self.library = SqlLibrary(self.engine)
        self.store = SqlArticles(self.engine)
        self.row = Article("a", "https://site/a", "通知", "正文", "学校", "", source_time_us=3)
        self.doc = dict(doc_id="a", title_clean="通知", body_clean="正文", knowledge_pool="core",
                        visibility="public", content_hash="hash", url=self.row.url)
        self.pieces = [dict(chunk_id=f"a#C{i:03}", chunk_index=i, chunk_total=2, doc_id="a",
                            text=str(i), embed_text=str(i)) for i in range(2)]

    def test_native_mysql_binding_preserves_query_strings(self):
        # 查询字面量与入参都可能含 URL 的问号或百分号，不能用字符串替换改写 SQL。
        url = "https://site/a?name=100%25"
        with reader(self.engine) as db:
            row = db.execute("SELECT 'a?b' AS literal_url, %s AS supplied", (url,)).fetchone()
            self.assertEqual("a?b", row["literal_url"])
            self.assertEqual(url, row["supplied"])

    def test_incremental_replacement_and_channel_isolation(self):
        for source in Source:
            self.library.apply(source, [self.doc], self.pieces)
        self.assertEqual(0, self.library.apply(Source.WEB, [self.doc], self.pieces)["documents"])
        self.library.apply(Source.WEB, [dict(self.doc, body_clean="短")], [dict(self.pieces[0], chunk_total=1)])
        self.assertEqual(1, self.library.verify()["web"]["chunks"])
        self.assertEqual(2, self.library.counts()["wechat"]["chunks"])
        self.assertEqual("正文", self.library.document(Source.WECHAT, "a")["body_clean"])
        self.assertEqual("短", self.library.document(Source.WEB, "a")["body_clean"])

    def test_rollback_after_deleting_old_chunks_and_before_confirming_batch(self):
        self.library.apply(Source.WEB, [self.doc], self.pieces)
        self.store.save(Source.WEB, [self.row])
        rows = self.store.pending(Source.WEB, 1)
        with self.assertRaises(sa.exc.IntegrityError):
            self.library.apply(Source.WEB, [dict(self.doc, body_clean="修改")], self.pieces * 2, batch=rows)
        self.engine.dispose()
        self.assertEqual(2, self.library.verify()["web"]["chunks"])
        self.assertEqual("正文", self.library.document(Source.WEB, "a")["body_clean"])
        self.assertEqual(rows, self.store.pending(Source.WEB, 1))

    def test_newer_edit_survives_slow_processing_and_unchanged_refresh(self):
        self.store.save(Source.WEB, [self.row])
        rows = self.store.pending(Source.WEB, 1)
        updated = replace(self.row, title="更正通知", source_time_us=5)
        self.assertEqual(1, self.store.save(Source.WEB, [updated]))
        with self.assertRaisesRegex(RuntimeError, "已更新"):
            self.library.apply(Source.WEB, [self.doc], self.pieces, batch=rows)
        self.assertEqual(0, self.store.save(Source.WEB, [self.row]))
        current = self.store.pending(Source.WEB, 1)
        self.assertEqual("更正通知", current[0]["title"])
        self.library.apply(Source.WEB, [self.doc], self.pieces, batch=current)
        self.assertEqual(0, self.store.save(Source.WEB, [replace(updated, source_time_us=7)]))
        self.assertEqual([], self.store.pending(Source.WEB, 1))
        self.assertEqual(7, self.store.last_time(Source.WEB))

    def test_wechat_link_signature_change_preserves_legacy_identity(self):
        import hashlib
        from ccnu_app.models import wechat_doc_id

        url = "https://mp.weixin.qq.com/s?__biz=mock%3D&mid=123&idx=1&sn="
        old_id = "WX-" + hashlib.sha256(b"mock=|123|1").hexdigest()[:16]
        self.library.apply(Source.WECHAT, [dict(self.doc, doc_id=old_id, url=url + "old", visibility="project")],
                           [dict(p, doc_id=old_id) for p in self.pieces])
        batch = [dict(article_id="account:1", url=url + "new")]
        self.assertEqual(old_id, wechat_doc_id("account:1", url + "new"))
        self.assertEqual("project", self.library.history(Source.WECHAT, batch)[0]["visibility"])

    def test_batched_cache_lookup_keeps_order_and_separates_hash_reuse(self):
        cache = SqlCache(self.engine, "m2", 2)
        docs = [dict(doc_id=key, content_hash="same") for key in ("b", "missing", "a", "b", "a")]
        with cache.writer() as writer:
            for doc in (docs[0], docs[2]):
                writer.write(dict(doc, summary=doc["doc_id"]))
        # 输入含乱序、缺失和重复的主键。每两篇查一次，未命中也必须保留位置。
        queries = []

        def count_reads(conn, cursor, statement, params, context, many):
            if "processing_cache" in statement:
                queries.append(statement)

        sa.event.listen(self.engine, "before_cursor_execute", count_reads)
        try:
            hits = list(cache.match_documents(docs))
        finally:
            sa.event.remove(self.engine, "before_cursor_execute", count_reads)
        self.assertEqual(3, len(queries))
        self.assertEqual(docs, [doc for doc, _ in hits])
        self.assertEqual(["b", None, "a", "b", "a"], [row and row["summary"] for _, row in hits])
        # 自动复用只用于加工阶段。精确记录优先，溯源父页和批次范围外的记录不参与。
        parent = dict(docs[0], retrieval_enabled=False)
        reused = cache.match_documents([*docs[:2], parent], allow_hash=True)
        self.assertEqual(["b", "a", None], [row and row["summary"] for _, row in reused])
        self.assertIsNone(next(cache.scoped([]).match_documents(docs))[1])

    def test_database_cache_upsert_flush_and_reopen(self):
        cache = SqlCache(self.engine, "m2", 2)
        original = dict(doc_id="a", content_hash="hash", summary="初始摘要")
        with cache.writer() as writer:
            writer.write(original)
            writer.write(dict(original, doc_id="b", error="失败"))
            writer.flush()
        with cache.writer() as writer:
            writer.write(dict(original, summary="新摘要"))
        self.assertEqual(1, cache.count())
        self.engine.dispose()
        exact, by_hash = cache.indexes()
        self.assertEqual({("a", "hash")}, exact)
        self.assertEqual({"hash"}, by_hash)
        doc = {"doc_id": "a", "content_hash": "hash"}
        self.assertEqual("新摘要", next(cache.match_documents([doc]))[1]["summary"])
        ocr = SqlCache(self.engine, "ocr", 10)
        with ocr.writer() as writer:
            writer.write(dict(sha256="hash", body="图片文字", needs_ocr=False))
        self.assertEqual("图片文字", next(ocr.records())["body"])
