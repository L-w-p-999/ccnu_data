"""SQLAlchemy 实现的增量仓储。业务层无需关心自增列、事务或 SQL 方言。"""

import hashlib
import json
import time
from dataclasses import asdict
from uuid import uuid4

import sqlalchemy as sa

from ccnu_app.models import Article, Source, wechat_doc_id
from . import database as db
from .queue import guard_write, mark_received


def _json(row: dict) -> str:
    return json.dumps(row, ensure_ascii=False, separators=(",", ":"))


def _document(channel: str, row: dict) -> dict:
    # 只把大段正文移出 JSON，保留原始元数据，包括未显式声明 retrieval_enabled 的历史文档。
    fields = row.copy()
    body = fields.pop("body_clean")
    return dict(channel=channel, url_hash=hashlib.sha256(row.get('url', '').encode()).hexdigest(),
                doc_id=row["doc_id"], title=row.get("title_normalized") or row["title_clean"],
                body=body, pool=row["knowledge_pool"], visibility=row["visibility"],
                retrieval_enabled=row.get("retrieval_enabled", True), parent_doc_id=row.get("parent_doc_id") or None,
                content_hash=row["content_hash"], metadata_json=_json(fields))


def _chunk(channel: str, row: dict) -> dict:
    fields = row.copy()
    # 正文与带上下文的向量化文本均保留，便于重建下游索引。
    return dict(channel=channel, chunk_id=row["chunk_id"], doc_id=row["doc_id"], position=row["chunk_index"],
                body=fields.pop("text"), embed_text=fields.pop("embed_text"), metadata_json=_json(fields))


class SqlArticles:
    """官网和公众号共用的接收表。单执行器串行写入，每个批次是一个独立事务。"""

    def __init__(self, engine: sa.Engine):
        self.engine = engine

    def counts(self) -> dict[str, int]:
        """哪一路尚未写入也显示零条，与加工后的文档数分开统计。"""
        a = db.articles
        result = {source.value: 0 for source in Source}
        with self.engine.connect() as conn:
            for channel, count in conn.execute(sa.select(a.c.channel, sa.func.count()).group_by(a.c.channel)):
                result[channel] = count
        return result

    def pending(self, channel: Source, limit: int) -> list[dict]:
        """只取最早的一批变更。加工时释放连接，提交时复查 token 防止覆盖新内容。"""
        a = db.articles
        query = sa.select(a).where(a.c.channel == channel.value, a.c.pending.is_(True)).order_by(
            a.c.updated_at, a.c.article_id).limit(limit)
        with self.engine.connect() as conn:
            return [dict(url=r.url, title=r.title, body=r.body, source=r.publisher, token=r.token,
                         published=r.published_at[:10], article_id=r.article_id, account_id=r.account_id)
                    for r in conn.execute(query)]

    def last_time(self, channel: Source) -> int:
        a = db.articles
        with self.engine.connect() as conn:
            return conn.scalar(sa.select(sa.func.max(a.c.source_time_us)).where(a.c.channel == channel.value)) or 0

    def known(self, channel: Source, ids: list[str]) -> set[str]:
        a = db.articles
        with self.engine.connect() as conn:
            return set(conn.scalars(sa.select(a.c.article_id).where(
                a.c.channel == channel.value, a.c.article_id.in_(ids))))

    def save(self, channel: Source, articles: list[Article]) -> int:
        # 先检查整批，避免错误记录留下半页数据。源站可能在相邻栏目重复返回同一文章。
        a = db.articles
        rows = {}
        for article in articles:
            if not all(value.strip() for value in (article.article_id, article.title, article.body, article.url)):
                raise ValueError("渠道文章缺少编号、标题、正文或原文地址")
            row = asdict(article)
            row.update(channel=channel.value, updated_at=int(time.time()), token=uuid4().hex, pending=True,
                       content_hash=hashlib.sha256(article.body.encode("utf-8")).hexdigest())
            rows[article.article_id] = row
        if not rows:
            return 0
        # 官网原库的读取位置随本批一起提交。公众号同一账号下的重复文章不会跨渠道覆盖。
        with self.engine.begin() as conn:
            guard_write(conn)
            columns = [a.c.article_id, a.c.content_hash, a.c.source_time_us, a.c.title, a.c.url,
                       a.c.account_id, a.c.publisher, a.c.published_at]
            existing = {r.article_id: r for r in conn.execute(sa.select(*columns).where(
                a.c.channel == channel.value, a.c.article_id.in_(list(rows)))).mappings()}
            inserts, changes = [], 0
            for key, data in rows.items():
                old = existing.get(key)
                if old is None:
                    inserts.append(data)
                elif data["source_time_us"] >= old.source_time_us:
                    update = a.update().where(a.c.channel == channel.value, a.c.article_id == key)
                    if any(data[k] != v for k, v in old.items() if k != "source_time_us"):
                        conn.execute(update.values(**data))
                        changes += 1
                    elif data["source_time_us"] > old.source_time_us:
                        # 内容未变，只推进采集时间，既不丢掉未完成任务，也不触发重新切块。
                        conn.execute(update.values(source_time_us=data["source_time_us"]))
            if inserts:
                conn.execute(a.insert(), inserts)
            if inserts or changes:
                mark_received(conn, channel.value)
        return len(inserts) + changes


class SqlLibrary:
    def __init__(self, engine: sa.Engine):
        self.engine = engine

    def counts(self) -> dict:
        result = {source.value: {} for source in Source}
        with self.engine.connect() as conn:
            for table in (db.documents, db.chunks):
                totals = dict(conn.execute(sa.select(table.c.channel, sa.func.count()).group_by(table.c.channel)).all())
                for name, row in result.items():
                    row[table.name] = totals.get(name, 0)
        return result

    def apply(self, source: Source, documents, chunks, *, batch=()) -> dict:
        """每个批次只写一次。正文、派生切块和完成标志要么全成功，要么全部回滚。"""
        name = source.value
        d, c, a = db.documents, db.chunks, db.articles
        docs = [_document(name, row) for row in documents]
        ids = {row["doc_id"] for row in docs}
        if len(ids) != len(docs):
            raise ValueError("同一批次的文档编号重复")
        pieces = [_chunk(name, row) for row in chunks]
        if any(row["doc_id"] not in ids for row in pieces):
            raise ValueError("切块指向本批次以外的文档")
        with self.engine.begin() as conn:
            guard_write(conn)
            if batch:
                tokens = {r["article_id"]: r["token"] for r in batch}
                where = (a.c.channel == name) & a.c.article_id.in_(tokens) & a.c.pending.is_(True)
                locked = sa.select(a.c.article_id, a.c.token).where(where).with_for_update()
                if dict(conn.execute(locked).all()) != tokens:
                    raise RuntimeError("加工期间文章已更新，本批次需重新读取")

            target = (d.c.channel == name) & d.c.doc_id.in_(ids)
            existing = {row.doc_id: row for row in conn.execute(sa.select(d).where(target).with_for_update()).mappings()}
            inserts, updates = [], set()
            for doc in docs:
                key = doc["doc_id"]
                if key not in existing:
                    inserts.append(doc)
                elif existing[key] != doc:
                    updates.add(key)
                    conn.execute(d.update().where(d.c.channel == name, d.c.doc_id == key).values(**doc))
            if inserts:
                conn.execute(d.insert(), inserts)
            if updates:
                # 新正文可能更短。先清掉原来的所有片段，避免旧的尾块残留在检索结果中。
                conn.execute(c.delete().where(c.c.channel == name, c.c.doc_id.in_(updates)))
            changed = updates.union(row["doc_id"] for row in inserts)
            pieces = [row for row in pieces if row["doc_id"] in changed]
            if pieces:
                conn.execute(c.insert(), pieces)
            if batch:
                conn.execute(a.update().where(where).values(pending=False))
        return {"documents": len(changed), "chunks": len(pieces), "updated": len(updates)}

    def history(self, source, batch):
        # 链接签名或账号信息变化时仍沿用文档编号和访问范围，仅查询本批匹配项。
        d = db.documents
        keys = [hashlib.sha256(r["url"].encode()).hexdigest() for r in batch]
        ids = [wechat_doc_id(r["article_id"], r["url"]) for r in batch]
        with self.engine.connect() as conn:
            return [json.loads(raw) for raw in conn.scalars(sa.select(d.c.metadata_json).where(
                d.c.channel == source.value, sa.or_(d.c.url_hash.in_(keys), d.c.doc_id.in_(ids))))]

    def document(self, source: Source, doc_id: str) -> dict | None:
        d = db.documents
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(d.c.body, d.c.metadata_json).where(
                d.c.channel == source.value, d.c.doc_id == doc_id)).one_or_none()
        return None if row is None else {**json.loads(row.metadata_json), "body_clean": row.body, "channel": source.value}

    def stream(self, source):
        """显式评测时流式读取当前内容，避免把全库正文载入内存。"""
        d = db.documents
        stmt = sa.select(d.c.body, d.c.metadata_json).where(d.c.channel == source.value).order_by(d.c.doc_id)
        with self.engine.connect() as conn:
            for body, metadata in conn.execution_options(yield_per=200).execute(stmt):
                yield {**json.loads(metadata), "body_clean": body}

    def verify(self):
        # 外键和唯一键保证归属及位置唯一，另查缺块、尾块缺失以及可检索文档无切块。
        with self.engine.connect() as conn:
            bad = conn.exec_driver_sql("""
                SELECT d.channel,d.doc_id FROM documents d LEFT JOIN chunks c
                  ON c.channel=d.channel AND c.doc_id=d.doc_id
                GROUP BY d.channel,d.doc_id,d.retrieval_enabled
                HAVING (d.retrieval_enabled AND COUNT(c.chunk_id)=0)
                    OR MIN(c.position)<>0 OR MAX(c.position)+1<>COUNT(c.chunk_id)
                    OR MAX(CAST(JSON_EXTRACT(c.metadata_json,'$.chunk_total') AS UNSIGNED))<>COUNT(c.chunk_id)
                LIMIT 1""").first()
            if bad:
                raise ValueError(f"文档切块不完整 {bad.channel}/{bad.doc_id}")
        return self.counts()

    def save_benchmark(self, source: Source, files: dict[str, str]) -> None:
        t = db.artifacts
        with self.engine.begin() as conn:
            guard_write(conn)
            conn.execute(t.delete().where(t.c.channel == source.value, t.c.name.in_(files)))
            conn.execute(t.insert(), [dict(channel=source.value, name=name, content=value)
                                      for name, value in files.items()])
