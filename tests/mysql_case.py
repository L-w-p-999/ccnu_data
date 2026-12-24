"""集成测试独占一个启动时为空的本机测试库。绝不从工作区配置推断目标。"""

import os
import re

import sqlalchemy as sa

from ccnu_app.config import Settings
from ccnu_app.storage.database import open_database

# 部分测试会清空环境变量以检查配置行为，在加载测试时固定专用连接。
URL = os.getenv("CCNU_TEST_MYSQL", "")
PASSWORD = os.getenv("MYSQL_PASSWORD", "")
_engine = None


def mysql(case):
    global _engine
    if not URL:
        case.skipTest("集成测试需要 CCNU_TEST_MYSQL 指向空的本机测试库")
    if not re.fullmatch(r"mysql://[\w.-]+@127\.0\.0\.1:\d+/\w+_test", URL):
        raise ValueError("测试只接受本机 _test 库")
    if _engine is None:
        probe = sa.create_engine(sa.engine.make_url(URL).set(drivername="mysql+pymysql", password=PASSWORD))
        try:
            if sa.inspect(probe).get_table_names():
                raise ValueError("拒绝清空已有数据的库，请提供空白测试库")
        finally:
            probe.dispose()
        _engine = open_database(Settings(database=URL, mysql_password=PASSWORD))
    # 不重建表，不依赖 AUTO_INCREMENT 回到 1。先删子表，再清理此进程创建的其他业务表。
    with _engine.begin() as conn:
        names = set(sa.inspect(conn).get_table_names()) - {"schema_versions", "chunks"}
        for name in ["chunks", *sorted(names)]:
            conn.exec_driver_sql(f"DELETE FROM `{name}`")
    return _engine
