"""持久化采集队列、原始响应、网页正文和附件关系。"""

from __future__ import annotations

import hashlib
import time

from ccnu_app.storage.web import WebDB


class Store:
    def __init__(self, engine):
        self.db = WebDB(engine)

    def close(self):
        self.db.close()

    def last_request(self, host=None):
        if host:
            return self.db.execute("SELECT COALESCE(MAX(started), 0) FROM requests WHERE host=%s", (host,)).fetchone()[0]
        return self.db.execute("SELECT COALESCE(MAX(started), 0) FROM requests").fetchone()[0]

    def record_request(self, host, url):
        with self.db:
            return self.db.execute("INSERT INTO requests(host,url,started) VALUES(%s,%s,%s)",
                                   (host, url, time.time())).lastrowid

    def record_response(self, request_id, status, outcome, pause=None):
        # HTTP 结果和停站状态一起提交，使异常退出后仍能保留访问限制记录。
        with self.db:
            self.db.execute("UPDATE requests SET http_status=%s,outcome=%s WHERE id=%s", (status, outcome, request_id))
            if pause:
                self.db.execute("REPLACE INTO host_pauses VALUES(%s,%s,%s,%s)", pause)

    def is_paused(self, host):
        return self.db.execute("SELECT 1 FROM host_pauses WHERE host=%s", (host,)).fetchone() is not None

    def pauses(self):
        return self.rows("SELECT * FROM host_pauses ORDER BY host")

    def rows(self, sql, parameters=()):
        return [dict(row) for row in self.db.execute(sql, parameters)]

    def seed(self, url, source):
        with self.db:
            self._enqueue([(url, source, "list", 0, 0, None)])

    def _enqueue(self, jobs):
        self.db.executemany("INSERT IGNORE INTO web_jobs(url,source,kind,depth,position,parent) VALUES(%s,%s,%s,%s,%s,%s)", jobs)

    def job(self, source, kind):
        rows = self.rows(
            """SELECT * FROM web_jobs WHERE source=%s AND kind=%s AND status='待处理'
               ORDER BY position, depth, url LIMIT 1""", (source, kind))
        return rows[0] if rows else None

    def review(self):
        return self.rows("SELECT * FROM web_jobs WHERE status NOT IN ('已完成','待处理') OR detail<>'' ORDER BY source,url")

    def outcome(self, url, status, detail=""):
        with self.db:
            self.db.execute("UPDATE web_jobs SET status=%s,detail=%s WHERE url=%s", (status, detail, url))

    def capture(self, job, response, *, jobs=(), doc=None, problem=""):
        """原 HTML、正文索引、新发现任务和处理状态同事务落盘，支持断点恢复。"""

        url = job["url"]
        with self.db:
            self.db.execute("REPLACE INTO pages VALUES(%s,%s,%s,%s)",
                            (url, time.time(), hashlib.sha256(response.body).hexdigest(), response.body))
            self._enqueue(jobs)
            if doc:
                self.db.executemany("INSERT IGNORE INTO attachment_links(parent_url,url,name) VALUES(%s,%s,%s)",
                                    ((url, address, name) for name, address in doc.attachments))
                self.add_embedded_pdfs(url, doc.embedded_pdfs)
                if doc.title and doc.body and not problem:
                    self.db.execute("INSERT INTO web_documents VALUES(%s,%s,%s,%s,%s)",
                                    (url, doc.title, doc.published, doc.body, job["source"]))
            self.db.execute("UPDATE web_jobs SET status=%s,detail='' WHERE url=%s", (problem or "已完成", url))

    def attachments(self):
        return self.rows("SELECT * FROM attachment_links ORDER BY parent_url,name")

    def add_embedded_pdfs(self, parent, embedded_pdfs):
        """登记页面内嵌文档，复扫缓存时保留已验证过的状态。"""

        self.db.executemany("""
            INSERT IGNORE INTO attachment_links(parent_url,url,name,status) VALUES(%s,%s,%s,%s)
        """, ((parent, url, name, "内嵌 PDF 待验证") for name, url in embedded_pdfs))

    def refresh_article(self, url, response, doc):
        """复查成功后才替换全文及搜索索引。短暂空页面不能覆盖已有内容，历史附件关系保留。"""
        if not doc.title.strip() or not doc.body.strip():
            return False
        old = self.db.execute("SELECT title,published,body FROM web_documents WHERE url=%s", (url,)).fetchone()
        if not old or tuple(old) == (doc.title, doc.published, doc.body):
            return False
        with self.db:
            self.db.execute("UPDATE pages SET retrieved=%s,sha256=%s,html=%s WHERE url=%s",
                            (time.time(), hashlib.sha256(response.body).hexdigest(), response.body, url))
            self.db.execute("UPDATE web_documents SET title=%s,published=%s,body=%s WHERE url=%s",
                            (doc.title, doc.published, doc.body, url))
            self.db.executemany("INSERT IGNORE INTO attachment_links(parent_url,url,name) VALUES(%s,%s,%s)",
                                ((url, address, name) for name, address in doc.attachments))
            self.add_embedded_pdfs(url, doc.embedded_pdfs)
        return True

    def capture_dfs_article(self, url, parent, response, doc):
        """与栏目试点共用正文库，已成功入库的文章继续沿用原记录。"""

        self.capture_article(url, parent, response, doc, "官网深度优先", 0)

    def capture_article(self, url, parent, response, doc, source, depth, problem=""):
        """遍历任务和栏目试点共用存储，已存在的文档不重复写入索引。"""

        if self.db.execute("SELECT 1 FROM web_documents WHERE url=%s", (url,)).fetchone():
            return
        with self.db:
            self._enqueue([(url, source, "article", depth, 0, parent)])
            if not problem and not (doc.title and doc.body):
                problem = "正文为内嵌 PDF" if doc.embedded_pdfs else "未识别到正文"
            self.capture({"url": url, "source": source}, response, doc=doc, problem=problem)

    def search(self, phrase, limit=10):
        """按字面子串查询最新正文与附件，避免全文分词漏掉单字或中文专有名词。"""
        return self.rows("""SELECT url,title,source,published,parent_url,visibility,parse_status,
                   SUBSTRING(body,GREATEST(1,INSTR(body,%s)-50),180) AS excerpt
               FROM search_records_with_attachments_v2
               WHERE INSTR(title,%s)>0 OR INSTR(body,%s)>0
               ORDER BY (INSTR(title,%s)>0) DESC,published DESC,url LIMIT %s""",
                         (phrase, phrase, phrase, phrase, limit))
