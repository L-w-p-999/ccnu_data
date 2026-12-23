"""微信持久队列、审核账号、原件版本与旧正文表的事务投影。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from urllib.parse import urlsplit, parse_qs
from ccnu_pilot.access import Response
from .access import classify

from .parser import normalize_url, parse_article
from .source_policy import eligible

SCHEMA = """
CREATE TABLE IF NOT EXISTS wx_accounts(account_id TEXT PRIMARY KEY, metadata TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wx_sync_state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS wx_jobs(url TEXT PRIMARY KEY, evidence TEXT NOT NULL, expected_account TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS wx_articles(doc_id TEXT PRIMARY KEY, url TEXT UNIQUE NOT NULL, identity TEXT UNIQUE NOT NULL,
 account_id TEXT NOT NULL, metadata TEXT NOT NULL, content_status TEXT NOT NULL, content_hash TEXT NOT NULL, checked REAL NOT NULL);
CREATE TABLE IF NOT EXISTS wx_aliases(url TEXT PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES wx_articles(doc_id));
CREATE TABLE IF NOT EXISTS wx_versions(doc_id TEXT NOT NULL REFERENCES wx_articles(doc_id), version INTEGER NOT NULL,
 captured REAL NOT NULL, raw_hash TEXT NOT NULL, content_hash TEXT NOT NULL, html BLOB NOT NULL, metadata TEXT NOT NULL,
 PRIMARY KEY(doc_id,version));
CREATE TABLE IF NOT EXISTS wx_assets(doc_id TEXT NOT NULL REFERENCES wx_articles(doc_id), url TEXT NOT NULL, position INTEGER NOT NULL,
 sha256 TEXT NOT NULL DEFAULT '', mime TEXT NOT NULL DEFAULT '', data BLOB, status TEXT NOT NULL DEFAULT 'pending',
 PRIMARY KEY(doc_id,url));
CREATE TABLE IF NOT EXISTS wx_ocr_cache(sha256 TEXT NOT NULL, model TEXT NOT NULL, parser_version TEXT NOT NULL,
 body TEXT NOT NULL, PRIMARY KEY(sha256,model,parser_version));
CREATE TABLE IF NOT EXISTS wx_asset_originals(sha256 TEXT PRIMARY KEY, mime TEXT NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS wx_discovery(url TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending', checked REAL NOT NULL DEFAULT 0);
"""


def digest(value):
    return hashlib.sha256(value).hexdigest()


def load_accounts(registry_path=None, overlay_path=None):
    result = {}
    if registry_path and registry_path.exists():
        data = json.loads(registry_path.read_text(encoding="utf-8-sig"))
        relations = data.get("organization_wechat_accounts", [])
        for a in data.get("wechat_accounts", []):
            a = dict(a)
            a.setdefault("organization_ids", [r["organization_id"] for r in relations if r["wechat_account_id"] == a["wechat_account_id"]])
            result[a["wechat_account_id"]] = a
    if overlay_path and overlay_path.exists():
        for a in json.loads(overlay_path.read_text(encoding="utf-8-sig")).get("accounts", []):
            result[a["wechat_account_id"]] = {**result.get(a["wechat_account_id"], {}), **a}
    return list(result.values())


class Repository:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.db.executescript(SCHEMA)

    def sync_accounts(self, accounts):
        ids = [a["wechat_account_id"] for a in accounts]
        if len(ids) != len(set(ids)):
            raise ValueError("公众号 ID 重复")
        # 账号元数据与列表证据都没变时跳过 DELETE/逐篇重投影：全库重投影会让启动锁库数分钟。
        evidence = []
        for table in ("wx_dx_articles", "wx_url_import_articles"):
            exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            evidence.append(self.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if exists else None)
        signature = hashlib.sha256(json.dumps(
            {"accounts": sorted((a["wechat_account_id"], a) for a in accounts), "evidence": evidence},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        stored = self.db.execute("SELECT value FROM wx_sync_state WHERE key='accounts_signature'").fetchone()
        if stored and stored[0] == signature:
            return
        with self.db:
            self.db.execute("DELETE FROM wx_accounts")
            for a in accounts:
                if a.get("authority_tier", 3) not in (1, 2, 3):
                    raise ValueError("非法账号权威等级")
                self.db.execute("INSERT INTO wx_accounts VALUES(?,?)", (a["wechat_account_id"], json.dumps(a, ensure_ascii=False)))
            # 审核撤回后，旧正文也必须退出投影。
            for row in self.store.rows("SELECT * FROM wx_articles"):
                p = json.loads(row["metadata"])
                account = self.account(p)
                hint = self.db.execute("SELECT expected_account FROM wx_jobs WHERE url=?", (row["url"],)).fetchone()
                if hint and hint["expected_account"] and account and hint["expected_account"] != account["wechat_account_id"]:
                    account = None
                if account:
                    p.update({"account_id": account["wechat_account_id"], "source_id": account["wechat_account_id"],
                              "organization_ids": account["organization_ids"], "authority_tier": account.get("authority_tier", 3),
                              "org_group": account.get("org_group", "affiliated_or_media"), "evidence_url": account["evidence_url"]})
                    if row["content_status"] == "unverified":
                        p["content_status"] = text_status(p)
                    self.db.execute("UPDATE wx_articles SET account_id=?,metadata=?,content_status=? WHERE doc_id=?",
                        (p["account_id"], json.dumps(p, ensure_ascii=False), p["content_status"], row["doc_id"]))
                self._project(row["doc_id"])
            self.db.execute("INSERT OR REPLACE INTO wx_sync_state VALUES('accounts_signature',?)", (signature,))

    def enqueue(self, url, evidence, expected_account="", *, force=False):
        url = normalize_url(url)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO wx_jobs(url,evidence,expected_account) VALUES(?,?,?)", (url, evidence, expected_account))
            if force:
                # 保留 attempts 计数：监督式采集依赖它做连续失败跳过预算。
                self.db.execute("UPDATE wx_jobs SET status='pending',detail='' WHERE url=?", (url,))
        return url

    def account(self, parsed):
        matches = []
        for row in self.store.rows("SELECT metadata FROM wx_accounts"):
            a = json.loads(row["metadata"])
            if not eligible(a):
                continue
            if a.get('source_selection') == 'user_selected':
                if parsed.get('wechat_id') != a.get('original_id'):
                    continue
                if not all(parsed.get(k) for k in ('biz_id','mid','idx')):
                    continue
            if a.get("biz_id") and parsed.get("biz_id") == a["biz_id"]:
                matches.append(a)
            elif not a.get("biz_id") and parsed.get("wechat_id") in {a.get("wechat_id"), a.get("original_id")}:
                # 页面 user_name 是 gh_ 原始 ID 时，账户记录里可能存的是自定义微信号。
                matches.append(a)
        return matches[0] if len(matches) == 1 else None


    def account_by_id(self, aid):
        """按账号 ID 取回仍符合来源准入的账号元数据。"""
        if not aid:
            return None
        row = self.db.execute("SELECT metadata FROM wx_accounts WHERE account_id=?", (aid,)).fetchone()
        if not row:
            return None
        a = json.loads(row["metadata"])
        return a if eligible(a) else None

    def claim(self, parsed, url, resolved_url=None):
        """认领正文归属：页面稳定身份优先，页面无法确认时按队列来源兜底。

        返回 (account, claim)，claim 为 'page' / 'queue' / ''。
        页面明确指向另一个 biz 时视为冲突，不按队列来源认领，留给离线复核。
        """
        resolved_url = normalize_url(resolved_url or url)
        account = self.account(parsed)
        job = self.db.execute("SELECT expected_account FROM wx_jobs WHERE url=?", (url,)).fetchone()
        expected = job["expected_account"] if job else ""
        if account:
            if expected and account["wechat_account_id"] != expected:
                return None, ""
            return account, "page"
        candidate = self.account_by_id(expected)
        if not candidate:
            return None, ""
        expected_biz = candidate.get("biz_id")
        if expected_biz and parsed.get("biz_id") and parsed["biz_id"] != expected_biz:
            return None, ""
        expected_original = candidate.get("original_id")
        if expected_original and parsed.get("wechat_id") and parsed["wechat_id"] != expected_original:
            return None, ""
        if any(self.has_list_evidence(u, candidate) for u in {url, resolved_url}):
            return candidate, "queue"
        return None, ""

    def has_list_evidence(self, url, account):
        """列表证据：DataX 枚举，或 URL 导入包中明确归属该账号的条目。

        仅约束 user_selected 来源；审核通过的来源沿用原准入。导入包不是 DataX
        枚举，不能写入 wx_dx_articles 或声称 API 遍历完成。
        """
        if not account or account.get('source_selection') != 'user_selected':
            return True
        original = account.get('original_id')
        if not original:
            return False
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_dx_articles'").fetchone():
            if self.db.execute('SELECT 1 FROM wx_dx_articles WHERE url=? AND original_id=?',
                               (url, original)).fetchone():
                return True
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_url_import_articles'").fetchone():
            if self.db.execute('SELECT 1 FROM wx_url_import_articles WHERE url=? AND account_id=?',
                               (url, account['wechat_account_id'])).fetchone():
                return True
        return False

    def _merge_alias_record(self, keep, remove):
        """保留首次归档的 ID；将后来才证明同一身份的记录折叠为别名。"""
        did, old = keep["doc_id"], remove["doc_id"]
        self.db.execute("DELETE FROM fulltext WHERE url=?", (remove["url"],))
        self.db.execute("DELETE FROM documents WHERE url=?", (remove["url"],))
        for version in self.store.rows("SELECT * FROM wx_versions WHERE doc_id=? ORDER BY version", (old,)):
            number = self.db.execute("SELECT COALESCE(MAX(version),0)+1 FROM wx_versions WHERE doc_id=?", (did,)).fetchone()[0]
            self.db.execute("INSERT INTO wx_versions VALUES(?,?,?,?,?,?,?)", (did, number, version["captured"], version["raw_hash"], version["content_hash"], version["html"], version["metadata"]))
        self.db.execute("UPDATE wx_aliases SET doc_id=? WHERE doc_id=?", (did, old))
        self.db.execute("INSERT OR IGNORE INTO wx_assets SELECT ?,url,position,sha256,mime,data,status FROM wx_assets WHERE doc_id=?", (did, old))
        self.db.execute("DELETE FROM wx_assets WHERE doc_id=?", (old,))
        self.db.execute("DELETE FROM wx_versions WHERE doc_id=?", (old,))
        self.db.execute("DELETE FROM wx_articles WHERE doc_id=?", (old,))

    def capture(self, url, raw, *, cutoff=None, resolved_url=None, max_bytes=5 * 1024 * 1024):
        url = normalize_url(url)
        state = classify(Response(200, "text/html", raw), max_bytes=max_bytes)
        if state != "正常":
            raise ValueError(f"文章不可导入：{state}")
        resolved_url = normalize_url(resolved_url or url)
        parsed = parse_article(raw, resolved_url)
        for address in (url, resolved_url):
            query = parse_qs(urlsplit(address).query)
            for parameter, field in (('__biz','biz_id'),('mid','mid'),('idx','idx')):
                if query.get(parameter) and parsed.get(field) != query[parameter][0]:
                    raise ValueError('文章URL与页面稳定身份冲突')
        if not parsed["title"] or not parsed["blocks"]:
            raise ValueError("未识别到推文标题或正文载体")
        account, identity_claim = self.claim(parsed, url, resolved_url)
        alias = self.db.execute("SELECT a.* FROM wx_articles a JOIN wx_aliases b USING(doc_id) WHERE b.url=?", (url,)).fetchone()
        identity_row = self.db.execute("SELECT * FROM wx_articles WHERE identity=?", (parsed["identity"],)).fetchone()
        if alias and identity_row and alias["doc_id"] != identity_row["doc_id"]:
            # 最早记录由首次版本的时间确定，而非本轮检查时间。
            first = lambda r: self.db.execute("SELECT MIN(captured) FROM wx_versions WHERE doc_id=?", (r["doc_id"],)).fetchone()[0]
            previous, duplicate = sorted((alias, identity_row), key=first)
        else:
            previous, duplicate = alias or identity_row, None
        did = previous["doc_id"] if previous else "WX-" + digest(parsed["identity"].encode())[:16]
        canonical = previous["url"] if previous else url
        if previous and previous["account_id"] and account and previous["account_id"] != account["wechat_account_id"]:
            raise ValueError("文章账号与已归档身份冲突")
        if account and not any(self.has_list_evidence(u, account) for u in {url, resolved_url}):
            account = None
        if previous and previous['account_id'] and not account:
            raise ValueError('本次页面账号未通过核验，保留旧有效正文')
        images = [b for b in parsed["blocks"] if b["kind"] == "image" and b["url"]]
        status = "unverified" if not account else text_status(parsed)
        if cutoff and parsed["published"] and parsed["published"] < cutoff:
            status = "out_of_window"
        parsed.update({"doc_id": did, "url": canonical, "account_id": account["wechat_account_id"] if account else "",
                       "source_kind": "wechat", "source_id": account["wechat_account_id"] if account else "",
                       "organization_ids": account.get("organization_ids", []) if account else [],
                       "authority_tier": account.get("authority_tier", 3) if account else 3,
                       "org_group": account.get("org_group", "affiliated_or_media") if account else "affiliated_or_media",
                       "content_status": status, "identity_claim": identity_claim,
                       "evidence_url": account.get("evidence_url", "") if account else ""})
        if account:
            parsed.update({k: account.get(k) for k in ('source_selection','identity_verified','subject_verified','original_id')})
        content_hash = digest(json.dumps([parsed["title"], parsed["published"], parsed["blocks"]], sort_keys=True, ensure_ascii=False).encode())
        with self.db:
            if duplicate:
                if previous["account_id"] and duplicate["account_id"] and previous["account_id"] != duplicate["account_id"]:
                    raise ValueError("文章别名存在账号冲突")
                self._merge_alias_record(previous, duplicate)
            # 复查内容未变时保留已完成 OCR，不产生新内容版本。
            if previous and previous["content_hash"] == content_hash:
                old = json.loads(previous["metadata"])
                if old.get("ocr_body") and status not in {"unverified", "out_of_window"}:
                    parsed.update({k: old[k] for k in ("ocr_body", "body", "content_status")})
                    status = parsed["content_status"]
            self.db.execute("INSERT INTO wx_articles VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(doc_id) DO UPDATE SET "
                "identity=excluded.identity,account_id=excluded.account_id,metadata=excluded.metadata,content_status=excluded.content_status,content_hash=excluded.content_hash,checked=excluded.checked",
                (did, canonical, parsed["identity"], parsed["account_id"], json.dumps(parsed, ensure_ascii=False), status, content_hash, time.time()))
            self.db.execute("INSERT INTO wx_aliases VALUES(?,?) ON CONFLICT(url) DO UPDATE SET doc_id=excluded.doc_id", (url, did))
            self.db.execute("INSERT INTO wx_aliases VALUES(?,?) ON CONFLICT(url) DO UPDATE SET doc_id=excluded.doc_id", (resolved_url, did))
            if not previous or previous["content_hash"] != content_hash:
                version = self.db.execute("SELECT COALESCE(MAX(version),0)+1 FROM wx_versions WHERE doc_id=?", (did,)).fetchone()[0]
                # 只存正文一份：版本表仅保留哈希与结构化元数据，不再存整页HTML。
                self.db.execute("INSERT INTO wx_versions VALUES(?,?,?,?,?,?,?)", (did, version, time.time(), digest(raw), content_hash, b'', json.dumps(parsed, ensure_ascii=False)))
            current_urls = {b["url"] for b in images}
            for old in self.store.rows("SELECT url FROM wx_assets WHERE doc_id=?", (did,)):
                if old["url"] not in current_urls:
                    self.db.execute("DELETE FROM wx_assets WHERE doc_id=? AND url=?", (did, old["url"]))
            for i, b in enumerate(images):
                self.db.execute("INSERT INTO wx_assets(doc_id,url,position) VALUES(?,?,?) ON CONFLICT(doc_id,url) DO UPDATE SET position=excluded.position", (did, b["url"], i))
            self._project(did, raw)
            self.db.execute("UPDATE wx_jobs SET status='done',detail='' WHERE url=?", (url,))
        return did

    def _project(self, did, raw=None):
        row = self.db.execute("SELECT * FROM wx_articles WHERE doc_id=?", (did,)).fetchone()
        p = json.loads(row["metadata"])
        url = row["url"]
        self.db.execute("DELETE FROM fulltext WHERE url=?", (url,))
        self.db.execute("DELETE FROM documents WHERE url=?", (url,))
        account = self.account_by_id(row["account_id"]) if row["account_id"] else self.account(p)
        if account and not self.has_list_evidence(url, account):
            account = None
        if row["content_status"] in {"unverified", "pending_ocr", "deleted", "out_of_window"} or not account or not p["body"].strip() or not p["title"]:
            return
        source = account["display_name"] + "（微信公众号）"
        self.db.execute("INSERT OR IGNORE INTO jobs(url,source,kind,depth,position,status) VALUES(?,?, 'article',0,0,'已完成')", (url, source))
        if raw is not None:
            sha = digest(raw)
        else:
            prior = self.db.execute("SELECT raw_hash FROM wx_versions WHERE doc_id=? ORDER BY version DESC LIMIT 1", (did,)).fetchone()
            sha = prior[0] if prior else ""
        # 只存正文一份：pages 仅为 documents 外键占位，不重复存HTML；原始哈希保留可审计。
        self.db.execute("INSERT INTO pages VALUES(?,?,?,?) ON CONFLICT(url) DO UPDATE SET retrieved=excluded.retrieved,sha256=excluded.sha256,html=excluded.html", (url, time.time(), sha, b''))
        self.db.execute("INSERT INTO documents(url,title,published,body,source) VALUES(?,?,?,?,?)", (url, p["title"], p["published"], p["body"], source))
        self.db.execute("INSERT INTO fulltext VALUES(?,?,?)", (url, p["title"], p["body"]))
        for link in p.get("links", []):
            target = urlsplit(link)
            if (target.scheme == "https" and target.hostname and
                    (target.hostname == "ccnu.edu.cn" or target.hostname.endswith(".ccnu.edu.cn"))
                    and not target.username and not target.password and target.port in (None, 443)
                    and (re.search(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar)(?:$|\?)", link, re.I)
                         or target.path == "/system/_content/download.jsp")):
                self.db.execute("INSERT OR IGNORE INTO attachment_links(parent_url,url,name) VALUES(?,?,?)", (url, link, target.path.rsplit("/", 1)[-1]))

    def save_asset(self, did, url, data, mime):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO wx_asset_originals VALUES(?,?,?)", (digest(data), mime, data))
            self.db.execute("UPDATE wx_assets SET data=?,sha256=?,mime=?,status='saved' WHERE doc_id=? AND url=?", (data, digest(data), mime, did, url))

    def mark_deleted(self, url, raw):
        row = self.db.execute("SELECT a.* FROM wx_articles a JOIN wx_aliases b USING(doc_id) WHERE b.url=?", (normalize_url(url),)).fetchone()
        with self.db:
            if row:
                p = json.loads(row["metadata"])
                p["content_status"] = "deleted"
                meta = json.dumps(p, ensure_ascii=False)
                version = self.db.execute("SELECT MAX(version)+1 FROM wx_versions WHERE doc_id=?", (row["doc_id"],)).fetchone()[0]
                if row["content_status"] != "deleted":
                    self.db.execute("INSERT INTO wx_versions VALUES(?,?,?,?,?,?,?)", (row["doc_id"], version, time.time(), digest(raw), digest(b"deleted"), b'', meta))
                self.db.execute("UPDATE wx_articles SET content_status='deleted',metadata=?,checked=? WHERE doc_id=?", (meta, time.time(), row["doc_id"]))
                self._project(row["doc_id"])
            self.db.execute("UPDATE wx_jobs SET status='deleted',detail='明确删除提示' WHERE url=?", (normalize_url(url),))

    def report(self):
        return snapshot_payload(self.db)


def text_status(parsed):
    images = any(b["kind"] == "image" for b in parsed["blocks"])
    if not parsed["body"].strip() or (images and len(re.sub(r"\s+", "", parsed["body"])) < 40):
        return "pending_ocr"
    return "partial" if images else "readable"


def snapshot_payload(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_articles'").fetchone():
        return {}
    rows = lambda sql: [dict(r) for r in db.execute(sql)]
    articles = [json.loads(r["metadata"]) | {"checked": r["checked"], "content_status": r["content_status"]} for r in rows("SELECT * FROM wx_articles ORDER BY doc_id")]
    discovery = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_dx_inputs'").fetchone():
        from .datax import discovery_status
        class FrozenRepo:
            pass
        repo = FrozenRepo()
        repo.db = db
        # 不在只读快照事务中迁移表。
        discovery = discovery_status(repo, initialize_state=False)
    return {"schema_version": 1, "discovery_complete": False, "datax_discovery": discovery,
            "datax_publication": (json.loads(db.execute("SELECT value FROM wx_dx_settings WHERE key='publication_status'").fetchone()[0])
                if discovery and db.execute("SELECT value FROM wx_dx_settings WHERE key='publication_status'").fetchone() else {}),
            "accounts": [json.loads(r["metadata"]) for r in rows("SELECT metadata FROM wx_accounts ORDER BY account_id")],
            "articles": articles,
            "unreadable": (rows("SELECT url,status,http_status,sha256,captured FROM wx_browser_unreadable ORDER BY url")
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='wx_browser_unreadable'").fetchone() else []),
            "assets": rows("SELECT doc_id,url,position,sha256,mime,status FROM wx_assets ORDER BY doc_id,position"),
            "jobs": rows("SELECT * FROM wx_jobs ORDER BY url"),
            "versions": rows("SELECT doc_id,version,captured,raw_hash,content_hash FROM wx_versions ORDER BY doc_id,version"),
            "pauses": rows("SELECT * FROM host_pauses WHERE host='mp.weixin.qq.com'"),
            "counts": dict(Counter(a["content_status"] for a in articles))}
