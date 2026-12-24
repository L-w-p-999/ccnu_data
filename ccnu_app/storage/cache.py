"""MySQL 加工缓存。按文档和内容摘要复用语义加工与 OCR 结果。"""

import json
from contextlib import contextmanager
from itertools import batched

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from .queue import guard_write
from .database import cache


class _Batch:
    def __init__(self, engine, kind, size):
        self.engine, self.kind, self.size = engine, kind, size
        self.rows = []
        # 同一文档和摘要只保留一份有效结果，允许实时加工订正已保存的内容。
        stmt = mysql.insert(cache)
        self.stmt = stmt.on_duplicate_key_update(content=stmt.inserted.content)

    def write(self, record: dict):
        """按缓存类型生成联合主键。序列化集中在存储层，调用方直接提交加工结果。"""
        if self.kind == "m2":
            if record.get("error"):
                return
            doc_id, digest = record["doc_id"], record["content_hash"]
            if not doc_id:
                raise ValueError("加工缓存缺少文档编号")
        else:
            doc_id, digest = "", record["sha256"]
        if not digest:
            raise ValueError("加工缓存缺少内容摘要")
        content = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.rows.append(dict(kind=self.kind, doc_id=doc_id, digest=digest, content=content))
        if len(self.rows) >= self.size:
            self.flush()

    def flush(self):
        if self.rows:
            with self.engine.begin() as conn:
                guard_write(conn)
                conn.execute(self.stmt, self.rows)
            self.rows.clear()


class SqlCache:
    def __init__(self, engine: sa.Engine, kind: str, batch_size: int, *, digests=None):
        if engine is None:
            raise ValueError("加工缓存需要 MySQL 连接")
        if kind not in ("m2", "ocr"):
            raise ValueError("未知的加工缓存类型")
        self.digests = digests
        self.engine, self.kind, self.batch_size = engine, kind, batch_size

    def scoped(self, digests):
        """限制当前批次的读取范围，写入仍复用同一张表。不能修改其他线程持有的缓存对象。"""
        return SqlCache(self.engine, self.kind, self.batch_size, digests=set(digests))

    def __str__(self):
        return f"processing_cache/{self.kind}"

    @contextmanager
    def writer(self):
        batch = _Batch(self.engine, self.kind, self.batch_size)
        yield batch
        batch.flush()

    def records(self):
        with self.engine.connect() as conn:
            query = sa.select(cache.c.content).where(cache.c.kind == self.kind)
            if self.digests is not None:
                query = query.where(cache.c.digest.in_(self.digests))
            for content in conn.scalars(query.execution_options(yield_per=self.batch_size)):
                yield json.loads(content)

    def indexes(self):
        """批量任务筛选时只读主键，避免为了统计命中率加载全部语义结果。"""
        exact, hashes = set(), set()
        with self.engine.connect() as conn:
            stmt = sa.select(cache.c.doc_id, cache.c.digest).where(cache.c.kind == self.kind)
            if self.digests is not None:
                stmt = stmt.where(cache.c.digest.in_(self.digests))
            for doc_id, digest in conn.execute(stmt.execution_options(yield_per=self.batch_size)):
                exact.add((doc_id, digest))
                hashes.add(digest)
        return exact, hashes

    def match_documents(self, docs, *, allow_hash=False):
        """按输入顺序返回文档和命中的 M2 结果，未命中时返回 None。

        每批只发一次查询。导出只认本篇文档的结果，推理前才允许借用同正文的
        其他文档。借用时由加工层重建标题、来源、链接等文档信息，不能直接混用。
        """
        if self.kind != "m2":
            raise ValueError("文档匹配只适用于语义加工缓存")
        for batch in batched(docs, self.batch_size):
            keys = {(doc["doc_id"], doc["content_hash"]) for doc in batch
                    if doc.get("retrieval_enabled", True)
                    and (self.digests is None or doc["content_hash"] in self.digests)}
            exact, shared = {}, {}
            if keys:
                stmt = sa.select(cache.c.doc_id, cache.c.digest, cache.c.content).where(cache.c.kind == "m2")
                if allow_hash:
                    # 同摘要有多条记录时，按编号稳定选择一个来源。精确命中始终优先。
                    stmt = stmt.where(cache.c.digest.in_({h for _, h in keys})).order_by(cache.c.doc_id)
                else:
                    stmt = stmt.where(sa.tuple_(cache.c.doc_id, cache.c.digest).in_(keys))
                with self.engine.connect() as conn:
                    for doc_id, digest, content in conn.execute(stmt):
                        record = json.loads(content)
                        exact[doc_id, digest] = record
                        if allow_hash:
                            shared.setdefault(digest, record)
            # 先归还连接，再把结果交给可能写库或请求模型的上层。
            for doc in batch:
                digest = doc.get("content_hash")
                record = exact.get((doc["doc_id"], digest), shared.get(digest))
                yield doc, record if doc.get("retrieval_enabled", True) else None

    def count(self):
        with self.engine.connect() as conn:
            return conn.scalar(sa.select(sa.func.count()).select_from(cache).where(cache.c.kind == self.kind))
