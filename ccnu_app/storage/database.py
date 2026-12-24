"""MySQL 表定义、连接池和命名锁。首次连接按同一份元数据建表，已有库只核对结构。"""

import hashlib
from contextlib import contextmanager

import sqlalchemy as sa
from sqlalchemy.dialects.mysql import LONGTEXT

from ccnu_app.config import Settings

metadata = sa.MetaData()
long_text = LONGTEXT()
C = sa.Column
ID = sa.String(64)

versions = sa.Table("schema_versions", metadata, C("version", sa.Integer, primary_key=True))

# 两个采集任务写同一张接收表，账号名、单位名和主题标签都不参与渠道判断。
# 每篇只保留当前内容。pending 标记待加工行，token 用于识别加工期间再次发生的修改。
articles = sa.Table(
    "channel_articles", metadata,
    C("channel", sa.String(16), primary_key=True), C("article_id", sa.String(160), primary_key=True),
    C("url", sa.Text, nullable=False), C("publisher", sa.Text, nullable=False),
    C("account_id", sa.String(160), nullable=False), C("published_at", sa.String(48), nullable=False),
    C("title", sa.Text, nullable=False), C("body", long_text, nullable=False),
    C("content_hash", ID, nullable=False), C("source_time_us", sa.BigInteger, nullable=False),
    C("updated_at", sa.BigInteger, nullable=False),
    C("pending", sa.Boolean, nullable=False, server_default="1"), C("token", ID, nullable=False),
    sa.Index("ix_pending", "channel", "pending", "updated_at", "article_id"),
    sa.Index("ix_channel_time", "channel", "source_time_us"),
)

# 按渠道和稳定编号更新文档、替换切块，不再复制整库。URL 摘要用于关联旧公众号资料。
documents = sa.Table(
    "documents", metadata,
    C("channel", sa.String(16), primary_key=True), C("doc_id", sa.String(160), primary_key=True),
    C("url_hash", ID),
    C("title", sa.Text, nullable=False), C("body", long_text, nullable=False),
    C("pool", sa.String(32), nullable=False), C("visibility", sa.String(32), nullable=False),
    C("retrieval_enabled", sa.Boolean, nullable=False), C("parent_doc_id", sa.String(160)),
    C("content_hash", ID, nullable=False), C("metadata_json", long_text, nullable=False),
    sa.Index("ix_document_url", "channel", "url_hash"),
    sa.Index("ix_document_filter", "channel", "pool", "visibility", "retrieval_enabled"),
    sa.Index("ix_document_parent", "channel", "parent_doc_id"),
)
chunks = sa.Table(
    "chunks", metadata,
    C("channel", sa.String(16), primary_key=True), C("chunk_id", sa.String(200), primary_key=True),
    C("doc_id", sa.String(160), nullable=False), C("position", sa.Integer, nullable=False),
    C("body", long_text, nullable=False), C("embed_text", long_text, nullable=False),
    C("metadata_json", long_text, nullable=False),
    sa.ForeignKeyConstraint(["channel", "doc_id"], ["documents.channel", "documents.doc_id"]),
    sa.UniqueConstraint("channel", "doc_id", "position"),
)
artifacts = sa.Table(
    "knowledge_artifacts", metadata,
    C("channel", sa.String(16), primary_key=True),
    C("name", sa.String(160), primary_key=True), C("content", long_text, nullable=False),
)
cache = sa.Table(
    "processing_cache", metadata,
    C("kind", sa.String(16), primary_key=True), C("doc_id", sa.String(160), primary_key=True),
    C("digest", ID, primary_key=True), C("content", long_text, nullable=False),
    sa.Index("ix_cache_digest", "kind", "digest"),
)
# 时间统一使用 UTC 秒，队列、重试及调度不依赖数据库系统的本地时区。
jobs = sa.Table(
    "jobs", metadata, C("id", ID, primary_key=True), C("task", sa.String(24), nullable=False),
    C("claim_token", ID),
    C("state", sa.String(16), nullable=False), C("attempts", sa.Integer, nullable=False),
    C("created_at", sa.BigInteger, nullable=False), C("due_at", sa.BigInteger, nullable=False),
    C("updated_at", sa.BigInteger, nullable=False), C("payload", sa.Text, nullable=False),
    C("result", long_text), C("error", sa.Text), C("stage", sa.String(80)),
    sa.Index("ix_job_due", "state", "due_at"),
)
schedules = sa.Table(
    "schedules", metadata, C("task", sa.String(24), primary_key=True),
    C("next_run", sa.BigInteger, nullable=False), C("interval_seconds", sa.Integer, nullable=False),
)
worker = sa.Table(
    "worker_state", metadata, C("id", sa.Integer, primary_key=True),
    C("pid", sa.Integer, nullable=False), C("heartbeat", sa.BigInteger, nullable=False),
    C("running", sa.Boolean, nullable=False),
)

# 为每个账号保存独立的分页游标、限流截止时间和加工进度。值只含业务状态，不存鉴权头。
sync_state = sa.Table(
    "sync_state", metadata, C("scope", ID, primary_key=True), C("name", sa.String(160), primary_key=True),
    C("data", long_text, nullable=False), C("due_at", sa.BigInteger),
    sa.Index("ix_sync_due", "scope", "due_at"),
)
# 按最坏情况预占费用。结算未知时保留预占，不能因为进程崩溃而再次扣款。
api_calls = sa.Table(
    "api_calls", metadata, C("id", ID, primary_key=True), C("operation", ID, nullable=False),
    C("endpoint", ID, nullable=False), C("created_at", sa.BigInteger, nullable=False),
    C("state", ID, nullable=False), C("cents", sa.Integer, nullable=False), C("request_id", sa.String(160)),
    sa.Index("ix_call_op", "operation", "created_at"), sa.Index("ix_call_time", "created_at"),
)

# 在建表处显式指定字符集和排序规则，避免不同部署的默认值把大小写不同的文档编号视为同一主键。
# InnoDB 同时保证外键及文档与切块更新的事务语义。
for table in metadata.tables.values():
    table.dialect_options["mysql"].update(engine="InnoDB", charset="utf8mb4", collate="utf8mb4_bin")


@contextmanager
def mysql_lock(engine: sa.Engine, purpose: str, *, wait=0):
    """按库、用途互斥。MySQL 命名锁属于连接，DDL 隐式提交和任务事务都不会提前释放它。"""
    # 同服务器下不同应用库不互相阻塞。截短摘要以符合 MySQL 对锁名的长度限制。
    suffix = hashlib.sha256(engine.url.database.encode()).hexdigest()[:40]
    name = f"ccnu:{purpose}:{suffix}"
    with engine.connect() as conn:
        acquired = conn.scalar(sa.text("SELECT GET_LOCK(:name, :wait)"), {"name": name, "wait": wait})
        if acquired != 1:
            raise RuntimeError("该应用库已有执行器，请用 submit 提交任务" if purpose == "worker" else "等待应用库初始化超时")
        try:
            identity = conn.scalar(sa.text("SELECT CONNECTION_ID()"))
            conn.commit()
            if purpose == "worker":
                engine._worker_lock = (name, identity)
            yield conn
        finally:
            if purpose == "worker":
                engine._worker_lock = None
            # 连接池的普通 rollback 不会释放命名锁。丢失连接时不能重连后误操作别人的锁。
            if not conn.invalidated:
                try:
                    conn.scalar(sa.text("SELECT RELEASE_LOCK(:name)"), {"name": name})
                except sa.exc.SQLAlchemyError:
                    conn.invalidate()
                    raise


def open_database(settings: Settings) -> sa.Engine:
    """连接已配置的应用库。密码仅作为驱动参数传入，地址、命令行和异常中无需拼入明文。"""
    if not isinstance(settings.database, str) or not settings.database.startswith("mysql://"):
        raise ValueError("应用数据库仅支持 MySQL")
    password = settings.database_password()
    if not password:
        raise ValueError("未配置 MySQL 密码，请填写 secrets.MYSQL_PASSWORD")
    url = sa.engine.make_url(settings.database).set(drivername="mysql+pymysql", password=password)
    engine = sa.create_engine(
        url, pool_pre_ping=True, pool_recycle=1800, hide_parameters=True,
        connect_args={"charset": "utf8mb4", "binary_prefix": True, "connect_timeout": 10, "read_timeout": 120, "write_timeout": 120},
    )
    try:
        # 连接用户只需要目标库权限，不自动创建库。先核对已有表，再用命名锁串行执行建表。
        with mysql_lock(engine, "schema", wait=30) as conn:
            tables = set(sa.inspect(conn).get_table_names())
            if tables and versions.name not in tables:
                raise ValueError("目标 MySQL 数据库已有其他业务表，请使用独立空库")
            # 结构编号只校验表结构，业务文档始终按渠道和文档 ID 原位更新。
            version = conn.scalar(sa.select(sa.func.max(versions.c.version))) if tables else None
            if version not in (None, 5):
                raise ValueError("应用库结构不兼容，不能直接覆盖")
            if version is None:
                from .web import initialize
                with mysql_lock(engine, "worker"):
                    # MySQL 的建表语句会隐式提交。先建标记表，最后再写入编号。
                    # 中途退出后空标记允许重新执行幂等建表，避免将半成品判为外部业务库。
                    if not tables:
                        versions.create(conn)
                    metadata.create_all(conn)
                    initialize(conn)
                    conn.execute(versions.insert().values(version=5))
                    conn.commit()
    except Exception:
        engine.dispose()
        raise
    return engine


def disk_info(engine):
    with engine.connect() as conn:
        size = conn.scalar(sa.text("SELECT sum(data_length + index_length) FROM information_schema.tables "
                                   "WHERE table_schema=DATABASE()"))
    return {"backend": "mysql", "estimated_bytes": int(size or 0)}
