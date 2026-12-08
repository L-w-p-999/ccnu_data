"""持久化采集队列、原始响应、网页正文和附件关系。"""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path

from .attachment_schema import SCHEMA as ATTACHMENT_SCHEMA


class Store:
    def __init__(self, db: Path):
        db.parent.mkdir(parents=True, exist_ok=True)
        # 多进程并行抓取时各进程同时建表/同步账号会短暂争用写锁；等 30 秒而不是 5 秒，
        # 避免刚启动就 sqlite3.OperationalError: database is locked（2026-12-04 实测）。
        self.db = sqlite3.connect(db, timeout=30)
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS jobs (
                url TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,
                depth INTEGER NOT NULL, position INTEGER NOT NULL, parent TEXT,
                status TEXT NOT NULL DEFAULT '待处理', detail TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY, host TEXT NOT NULL, url TEXT NOT NULL,
                started REAL NOT NULL, http_status INTEGER, outcome TEXT NOT NULL DEFAULT '已发出'
            );
            CREATE TABLE IF NOT EXISTS host_pauses (
                host TEXT PRIMARY KEY, url TEXT NOT NULL, status TEXT NOT NULL,
                retry_after TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pages (
                url TEXT PRIMARY KEY REFERENCES jobs(url), retrieved REAL NOT NULL,
                sha256 TEXT NOT NULL, html BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS documents (
                url TEXT PRIMARY KEY REFERENCES pages(url), title TEXT NOT NULL,
                published TEXT NOT NULL, body TEXT NOT NULL, source TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS fulltext USING fts5(url UNINDEXED, title, body, tokenize='trigram');
            CREATE TABLE IF NOT EXISTS attachment_links (
                parent_url TEXT NOT NULL REFERENCES pages(url), url TEXT NOT NULL,
                name TEXT NOT NULL, status TEXT NOT NULL DEFAULT '待正式下载渠道',
                PRIMARY KEY (parent_url, url)
            );
            CREATE TABLE IF NOT EXISTS pdf_documents (
                url TEXT PRIMARY KEY, parent_url TEXT NOT NULL REFERENCES jobs(url),
                title TEXT NOT NULL, published TEXT NOT NULL, body TEXT NOT NULL,
                source TEXT NOT NULL, sha256 TEXT NOT NULL, original BLOB NOT NULL
            );
            CREATE VIEW IF NOT EXISTS searchable_documents AS
                SELECT url,title,published,body,source,NULL AS parent_url FROM documents
                UNION ALL
                SELECT url,title,published,body,source,parent_url FROM pdf_documents;
        """)
        self.db.executescript(ATTACHMENT_SCHEMA)
        # 请求节流按出口分桶：不同代理 IP 各自 3.5 秒，互不排队。
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(requests)')}
        if 'bucket' not in columns:
            try:
                with self.db:
                    self.db.execute("ALTER TABLE requests ADD COLUMN bucket TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                # 多进程同时启动时可能都被判定缺列，后到者忽略重复列错误。
                if 'duplicate column' not in str(exc):
                    raise
        # 兼容早期附件表。既有记录没有单独标题时继续使用原下载链接文字。
        if "title" not in {row[1] for row in self.db.execute("PRAGMA table_info(attachment_versions)")}:
            with self.db:
                self.db.execute("ALTER TABLE attachment_versions ADD COLUMN title TEXT")

    def close(self):
        self.db.close()

    def last_request(self, host=None, bucket=None):
        if host and bucket is not None:
            return self.db.execute("SELECT COALESCE(MAX(started), 0) FROM requests WHERE host=? AND bucket=?",
                                   (host, bucket)).fetchone()[0]
        if host:
            return self.db.execute("SELECT COALESCE(MAX(started), 0) FROM requests WHERE host=?", (host,)).fetchone()[0]
        return self.db.execute("SELECT COALESCE(MAX(started), 0) FROM requests").fetchone()[0]

    def record_request(self, host, url, min_gap=0, bucket=''):
        # min_gap>0 时在同一次 BEGIN IMMEDIATE 事务里预约未来时间槽：多进程并行下仍保持
        # 全局最小间隔成立（后到者读到最新预订时间再顺延），不存在读改写竞争窗口。
        if min_gap <= 0:
            with self.db:
                return self.db.execute("INSERT INTO requests(host,url,started,bucket) VALUES(?,?,?,?)",
                                       (host, url, time.time(), bucket)).lastrowid
        try:
            self.db.execute('BEGIN IMMEDIATE')
            last = self.db.execute("SELECT COALESCE(MAX(started), 0) FROM requests WHERE host=? AND bucket=?",
                                   (host, bucket)).fetchone()[0]
            reserved = max(time.time(), last + min_gap)
            rowid = self.db.execute("INSERT INTO requests(host,url,started,bucket) VALUES(?,?,?,?)",
                                    (host, url, reserved, bucket)).lastrowid
            self.db.commit()
            return rowid
        except BaseException:
            self.db.rollback()
            raise

    def record_response(self, request_id, status, outcome, pause=None):
        # HTTP 结果和停站状态一起提交，使异常退出后仍能保留访问限制记录。
        with self.db:
            self.db.execute("UPDATE requests SET http_status=?,outcome=? WHERE id=?", (status, outcome, request_id))
            if pause:
                self.db.execute("INSERT OR REPLACE INTO host_pauses VALUES(?,?,?,?)", pause)

    def is_paused(self, host):
        return self.db.execute("SELECT 1 FROM host_pauses WHERE host=?", (host,)).fetchone() is not None

    def pauses(self):
        return self.rows("SELECT * FROM host_pauses ORDER BY host")

    def rows(self, sql, parameters=()):
        return [dict(row) for row in self.db.execute(sql, parameters)]

    def seed(self, url, source):
        with self.db:
            self._enqueue([(url, source, "list", 0, 0, None)])

    def _enqueue(self, jobs):
        self.db.executemany("INSERT OR IGNORE INTO jobs(url,source,kind,depth,position,parent) VALUES(?,?,?,?,?,?)", jobs)

    def job(self, source, kind):
        rows = self.rows(
            """SELECT * FROM jobs WHERE source=? AND kind=? AND status='待处理'
               ORDER BY position, depth, url LIMIT 1""", (source, kind))
        return rows[0] if rows else None

    def review(self):
        return self.rows("SELECT * FROM jobs WHERE status NOT IN ('已完成','待处理') OR detail<>'' ORDER BY source,url")

    def outcome(self, url, status, detail=""):
        with self.db:
            self.db.execute("UPDATE jobs SET status=?,detail=? WHERE url=?", (status, detail, url))

    def capture(self, job, response, *, jobs=(), doc=None, problem=""):
        """原 HTML、正文索引、新发现任务和处理状态同事务落盘，支持断点恢复。"""

        url = job["url"]
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO pages VALUES(?,?,?,?)",
                            (url, time.time(), hashlib.sha256(response.body).hexdigest(), response.body))
            self._enqueue(jobs)
            if doc:
                self.db.executemany("INSERT OR IGNORE INTO attachment_links(parent_url,url,name) VALUES(?,?,?)",
                                    ((url, address, name) for name, address in doc.attachments))
                self.add_embedded_pdfs(url, doc.embedded_pdfs)
                if doc.title and doc.body and not problem:
                    self.db.execute("INSERT INTO documents VALUES(?,?,?,?,?)",
                                    (url, doc.title, doc.published, doc.body, job["source"]))
                    self.db.execute("INSERT INTO fulltext VALUES(?,?,?)", (url, doc.title, doc.body))
            self.db.execute("UPDATE jobs SET status=?,detail='' WHERE url=?", (problem or "已完成", url))

    def attachments(self):
        return self.rows("SELECT * FROM attachment_links ORDER BY parent_url,name")

    def add_embedded_pdfs(self, parent, embedded_pdfs):
        """登记页面内嵌文档，复扫缓存时保留已验证过的状态。"""

        self.db.executemany("""
            INSERT OR IGNORE INTO attachment_links(parent_url,url,name,status) VALUES(?,?,?,?)
        """, ((parent, url, name, "内嵌 PDF 待验证") for name, url in embedded_pdfs))

    def capture_dfs_article(self, url, parent, response, doc):
        """与栏目试点共用正文库，已成功入库的文章继续沿用原记录。"""

        self.capture_article(url, parent, response, doc, "官网深度优先", 0)

    def capture_article(self, url, parent, response, doc, source, depth, problem=""):
        """遍历任务和栏目试点共用存储，已存在的文档不重复写入索引。"""

        if self.db.execute("SELECT 1 FROM documents WHERE url=?", (url,)).fetchone():
            return
        with self.db:
            self._enqueue([(url, source, "article", depth, 0, parent)])
            if not problem and not (doc.title and doc.body):
                problem = "正文为内嵌 PDF" if doc.embedded_pdfs else "未识别到正文"
            self.capture({"url": url, "source": source}, response, doc=doc, problem=problem)

    def search(self, phrase, limit=10):
        """超过两个字符走 trigram，短词使用子串匹配。MATCH 始终使用字面短语。"""

        phrase = phrase.strip()
        if not phrase:
            return []
        if len(phrase) < 3:
            return self.rows("""SELECT d.url,d.title,d.source,d.published,d.parent_url,d.visibility,
                                       d.parse_status,substr(d.body,1,300) AS excerpt
                                FROM search_records_with_attachments_v2 d
                                WHERE instr(d.title,?) OR instr(d.body,?) LIMIT ?""",
                             (phrase, phrase, limit))
        return self.rows(
            """SELECT d.url,d.title,d.source,d.published,d.parent_url,d.visibility,d.parse_status,
                      snippet(fulltext,2,'【','】','…',18) AS excerpt
               FROM fulltext JOIN search_records_with_attachments_v2 d ON d.search_key=fulltext.url
               WHERE fulltext MATCH ?
               ORDER BY bm25(fulltext,0,5,1),d.url LIMIT ?""", ('"' + phrase.replace('"', '""') + '"', limit))
