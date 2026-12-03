"""DataX请求、遍历进度与映射的SQLite持久状态。"""
import json

SCHEMA = '''
CREATE TABLE IF NOT EXISTS wx_dx_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wx_dx_calls (
 call_key TEXT PRIMARY KEY, endpoint TEXT NOT NULL, params TEXT NOT NULL,
 idempotency_key TEXT NOT NULL, created REAL NOT NULL, attempted REAL NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'pending', http_status INTEGER, response TEXT, error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS wx_dx_inputs (
 name TEXT PRIMARY KEY, metadata TEXT NOT NULL, original_id TEXT NOT NULL DEFAULT '',
 account_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', candidates TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS wx_dx_walks (
 walk_key TEXT PRIMARY KEY, endpoint TEXT NOT NULL, params TEXT NOT NULL, generation TEXT NOT NULL,
 cursor TEXT, expires TEXT, pages INTEGER NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'pending', detail TEXT NOT NULL DEFAULT '', seen TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS wx_dx_articles (
 original_id TEXT NOT NULL, url TEXT NOT NULL, article_id TEXT NOT NULL,
 account_id TEXT NOT NULL, metadata TEXT NOT NULL, PRIMARY KEY(original_id,url)
);
'''

def initialize(db):
    db.executescript(SCHEMA)
    if 'problems' not in {r[1] for r in db.execute('PRAGMA table_info(wx_dx_walks)')}:
        db.execute("ALTER TABLE wx_dx_walks ADD COLUMN problems TEXT NOT NULL DEFAULT '[]'")
        db.commit()
    if 'attempts' not in {r[1] for r in db.execute('PRAGMA table_info(wx_dx_calls)')}:
        db.execute("ALTER TABLE wx_dx_calls ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE wx_dx_calls SET attempts=1 WHERE attempted>0")
        db.commit()

def dumps(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'))

def rows(db,sql,args=()):
    return [dict(r) for r in db.execute(sql,args)]
