"""官网的 MySQL 原始数据和事务。网页、队列、附件与知识库共用应用连接池。"""

from decimal import Decimal
from dataclasses import dataclass
from contextlib import contextmanager


def initialize(conn):
    # 长链接用不可见的生成列去重；另保留前缀索引，加速按 URL 查找。不截断链接来换取唯一性。
    uid = """url_key BINARY(32) GENERATED ALWAYS AS (UNHEX(SHA2(url,256))) STORED INVISIBLE,
             UNIQUE KEY by_hash(url_key), KEY by_url(url(180))"""
    definitions = {
        "web_jobs": f"""url TEXT NOT NULL, source TEXT NOT NULL, kind VARCHAR(50) NOT NULL,
            depth INT NOT NULL, position INT NOT NULL, parent TEXT, status VARCHAR(255) NOT NULL DEFAULT '待处理',
            detail TEXT NOT NULL DEFAULT (''), {uid}""",
        "requests": """id BIGINT AUTO_INCREMENT PRIMARY KEY, host VARCHAR(255) NOT NULL, url TEXT NOT NULL,
            started DOUBLE NOT NULL, http_status INT, outcome TEXT NOT NULL DEFAULT ('已发出'),
            KEY by_host_time(host,started), KEY by_time(started)""",
        "host_pauses": "host VARCHAR(255) PRIMARY KEY, url TEXT NOT NULL, status TEXT NOT NULL, retry_after TEXT NOT NULL",
        "pages": f"""url TEXT NOT NULL, retrieved DOUBLE NOT NULL, sha256 CHAR(64) NOT NULL,
            html LONGBLOB NOT NULL, {uid}, KEY by_time(retrieved)""",
        "web_documents": f"""url TEXT NOT NULL, title TEXT NOT NULL, published VARCHAR(128) NOT NULL,
            body LONGTEXT NOT NULL, source TEXT NOT NULL, {uid}""",
        "attachment_links": """parent_url TEXT NOT NULL, url TEXT NOT NULL, name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT ('待正式下载渠道'), KEY by_parent(parent_url(180)),
            link_key BINARY(32) GENERATED ALWAYS AS
            (UNHEX(SHA2(CONCAT(parent_url,CHAR(0),url),256))) STORED INVISIBLE, UNIQUE KEY by_hash(link_key)""",
        "pdf_documents": f"""url TEXT NOT NULL, parent_url TEXT NOT NULL, title TEXT NOT NULL, published TEXT NOT NULL,
            body LONGTEXT NOT NULL, source TEXT NOT NULL, sha256 CHAR(64) NOT NULL, original LONGBLOB NOT NULL, {uid}""",
        # 历史附件超过 120 MiB，按 2 MiB 拆包存储，避免修改服务器全局 max_allowed_packet。
        "attachment_originals": """sha256 CHAR(64) NOT NULL, part_no INT NOT NULL, data LONGBLOB NOT NULL,
            PRIMARY KEY(sha256,part_no)""",
        "web_attachments": """attachment_id VARCHAR(160) PRIMARY KEY, version INT NOT NULL,
            parent_url TEXT NOT NULL, url TEXT NOT NULL, sha256 CHAR(64) NOT NULL, kind VARCHAR(64) NOT NULL,
            acquired_at VARCHAR(64) NOT NULL, acquisition TEXT NOT NULL, visibility VARCHAR(64) NOT NULL,
            parse_status TEXT NOT NULL, parse_detail TEXT, body LONGTEXT, title TEXT,
            KEY by_parent(parent_url(180)), KEY by_sha(sha256), KEY by_url(url(180))""",
        "bfs_jobs": f"""id BIGINT AUTO_INCREMENT PRIMARY KEY, url TEXT NOT NULL, host VARCHAR(255) NOT NULL,
            source TEXT NOT NULL, depth INT NOT NULL, kind VARCHAR(50) NOT NULL, parent TEXT,
            status VARCHAR(255) NOT NULL DEFAULT '待采', external_links INT NOT NULL DEFAULT 0,
            KEY frontier(status,depth,id), KEY by_host(host,status), {uid}""",
        "bfs_checks": "job_id BIGINT PRIMARY KEY, checked BIGINT NOT NULL",
        "bfs_retries": "job_id BIGINT PRIMARY KEY",
        "dfs_jobs": """scope VARCHAR(64) NOT NULL, url TEXT NOT NULL, `rank` TEXT NOT NULL, depth INT NOT NULL,
            parent TEXT, status VARCHAR(255) NOT NULL DEFAULT '待访问', filtered INT NOT NULL DEFAULT 0,
            url_key BINARY(32) GENERATED ALWAYS AS (UNHEX(SHA2(url,256))) STORED INVISIBLE,
            UNIQUE KEY by_scope(scope,url_key)""",
        "browser_attachment_attempts": """attachment_id VARCHAR(160) PRIMARY KEY, origin TEXT NOT NULL,
            status TEXT NOT NULL, paused INT NOT NULL""",
    }
    for table, columns in definitions.items():
        conn.exec_driver_sql(f"CREATE TABLE IF NOT EXISTS {table} ({columns}) ENGINE=InnoDB "
                             "DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin")
    conn.exec_driver_sql("""CREATE OR REPLACE SQL SECURITY INVOKER VIEW current_attachments AS
        SELECT * FROM web_attachments WHERE body IS NOT NULL""")
    conn.exec_driver_sql("""CREATE OR REPLACE SQL SECURITY INVOKER VIEW searchable_documents AS
        SELECT url,title,published,body,source,NULL AS parent_url FROM web_documents UNION ALL
        SELECT url,title,published,body,source,parent_url FROM pdf_documents""")
    conn.exec_driver_sql("""CREATE OR REPLACE SQL SECURITY INVOKER VIEW search_records_with_attachments_v2 AS
        SELECT url AS search_key,url,title,published,body,source,parent_url,'public' AS visibility,'可读' AS parse_status
        FROM searchable_documents d WHERE NOT EXISTS (SELECT 1 FROM current_attachments a WHERE a.url=d.url)
        UNION ALL SELECT a.attachment_id,a.url,COALESCE(a.title,l.name),COALESCE(d.published,''),a.body,j.source,
        a.parent_url,a.visibility,a.parse_status FROM current_attachments a JOIN attachment_links l
        ON l.parent_url=a.parent_url AND l.url=a.url JOIN web_jobs j ON j.url=a.parent_url
        LEFT JOIN web_documents d ON d.url=a.parent_url""")


PART_BYTES = 2 * 1024 * 1024


def parts(digest, data):
    for index, offset in enumerate(range(0, len(data) or 1, PART_BYTES)):
        yield digest, index, data[offset:offset + PART_BYTES]


def original(db, sha):
    return b"".join(row[0] for row in db.execute(
        "SELECT data FROM attachment_originals WHERE sha256=%s ORDER BY part_no", (sha,)))


class Row(dict):
    """报表同时需要按列名和位置读值。聚合统计的 DECIMAL 转为可写入 JSON 的整数。"""
    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return tuple(self.values())[key]
        return super().__getitem__(key)

    def __iter__(self):
        return iter(self.values())


class Result:
    def __init__(self, cursor):
        self.cursor = cursor
        self.lastrowid, self.rowcount = cursor.lastrowid, cursor.rowcount
        self.names = [column[0] for column in cursor.description or ()]

    def convert(self, row):
        return Row(zip(self.names, (int(v) if isinstance(v, Decimal) and v == int(v) else v for v in row)))

    def __iter__(self):
        return (self.convert(row) for row in self.cursor)

    def fetchone(self):
        row = self.cursor.fetchone()
        return None if row is None else self.convert(row)

    def fetchall(self):
        return list(self)


@dataclass(frozen=True)
class WebSubset:
    """把本批 URL 传给初筛与附件加工，避免为更新一篇正文扫描全部旧文章。"""
    engine: object
    urls: tuple[str, ...]


class WebDB:
    """短写事务使用同一连接。读请求默认自动提交，避免网络抓取期间持有旧快照。"""
    def __init__(self, engine):
        self.urls = engine.urls if isinstance(engine, WebSubset) else None
        engine = engine.engine if isinstance(engine, WebSubset) else engine
        self.engine = engine
        self.conn = engine.raw_connection()
        self.conn.autocommit(True)
        self.depth = 0

    def __enter__(self):
        if not self.depth:
            self.conn.begin()
        self.depth += 1
        return self

    def __exit__(self, error, *_):
        self.depth -= 1
        if not self.depth:
            if error:
                self.conn.rollback()
            else:
                self.conn.commit()

    def close(self):
        try:
            self.conn.rollback()
            self.conn.autocommit(False)
        finally:
            self.conn.close()

    def execute(self, sql, params=()):
        """交给 PyMySQL 原生绑定参数，避免误改查询中网址含有的问号与百分号。"""
        cursor = self.conn.cursor()
        cursor.execute(sql, params or None)
        return Result(cursor)

    def attachment_changed(self, row):
        """与原件写入共用事务，触发对应通知的增量加工。尚未收录的父页由正常拉取处理。"""
        parent = row["parent_url"]
        changed = self.execute("""
            UPDATE channel_articles SET pending=1, token=REPLACE(UUID(),'-',''), updated_at=UNIX_TIMESTAMP()
            WHERE channel='web' AND article_id=CONCAT('DOC-',LEFT(SHA2(%s,256),16)) AND url=%s
        """, (parent, parent))
        if changed.rowcount:
            # 保留可能存在的 incomplete 标志，避免官网尚在拉取时调度半批数据。
            self.execute("""
                INSERT INTO sync_state(scope,name,data) VALUES('received','web',JSON_OBJECT('generation',UUID()))
                ON DUPLICATE KEY UPDATE data=JSON_SET(data,'$.generation',UUID())
            """)

    def related(self, sql, *, column="parent_url", order="", has_where=False):
        """调用方给出固定表和列名，URL 始终走驱动绑定。独立全量导出时不设范围。"""
        if self.urls is not None:
            if not self.urls:
                return ()
            marks = ",".join("%s" for _ in self.urls)
            sql += (" AND " if has_where else " WHERE ") + f"{column} IN ({marks})"
        return self.execute(sql + order, self.urls or ())

    def executemany(self, sql, params):
        rows = list(params)
        if rows:
            with self.conn.cursor() as cursor:
                cursor.executemany(sql, rows)


@contextmanager
def reader(engine):
    db = WebDB(engine)
    try:
        with db:
            yield db
    finally:
        db.close()
