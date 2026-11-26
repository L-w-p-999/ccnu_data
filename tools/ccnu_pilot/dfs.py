"""从已登记的官网种子深度优先访问公开网页。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from ccnu_registry.html_extractors import parse_page

from .access import StopHost, classify
from .parse import parse_article

ARTICLE_PATH = re.compile(r"/info/\d+/\d+\.htm$")
NON_HTML_PATH = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|png|jpe?g|gif|svg|zip|rar|css|js)/?$", re.I)


def seed_scope(registry: Path, requested: list[str]):
    """从台账的公开内容入口生成精确主机白名单。"""

    rows = json.loads(registry.read_text(encoding="utf-8"))["rows"]
    available = {
        urlsplit(row["suggested_url"]).hostname
        for row in rows if row["use"] == "公开内容入口"
    }
    seeds = requested or ["https://www.ccnu.edu.cn/"]
    # 按本次显式种子的主机限制访问范围。增量启用站点时仍须先出现在官网台账中。
    hosts = {urlsplit(url).hostname for url in seeds}
    if not hosts <= available or any(_page_url(url, hosts) is None for url in seeds):
        raise ValueError("种子须使用官网台账中的公开 HTTPS 页面")
    return seeds, hosts


def _page_url(url: str, hosts: set[str]) -> str | None:
    """先校验主机的精确值，再保留网页路径。拒绝服务接口和附件入口。"""

    parts = urlsplit(url)
    if (parts.scheme not in {"https", "http"} or parts.hostname not in hosts
        or parts.netloc.lower() != parts.hostname or parts.query):
        return None
    path = parts.path or "/"
    if NON_HTML_PATH.search(path) or re.match(r"/(?:system|login|authserver|cas)(?:/|$)", path, re.I):
        return None
    return parts._replace(scheme="https", netloc=parts.hostname, path=path, fragment="").geturl()


def _enqueue(db, scope, url, rank, depth, parent):
    # 字符串前缀表达 DFS 树位置。已经排队的页面通过更靠前的支路发现时，更新其访问顺序。
    db.execute("""
        INSERT INTO dfs_jobs(scope,url,rank,depth,parent) VALUES(?,?,?,?,?)
        ON CONFLICT(scope,url) DO UPDATE SET rank=excluded.rank,depth=excluded.depth,parent=excluded.parent
        WHERE dfs_jobs.status='待访问' AND excluded.rank<dfs_jobs.rank
    """, (scope, url, rank, depth, parent))


def walk(store, seeds, hosts, access, *, max_depth=3, max_children=40, renderer=None):
    """保存遍历栈的顺序，恢复时沿用本次配置及已经访问的页面。"""

    from hashlib import sha256

    # 保留初版默认配置的队列标识，现有试点使用相同命令时直接续跑。
    scope_description = seeds if renderer is None and max_depth == 3 and max_children == 40 else [
        seeds, sorted(hosts), max_depth, max_children, bool(renderer)
    ]
    scope = sha256(json.dumps(scope_description, ensure_ascii=False).encode()).hexdigest()[:16]
    db = store.db
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS dfs_jobs (
            scope TEXT NOT NULL, url TEXT NOT NULL, rank TEXT NOT NULL, depth INTEGER NOT NULL,
            parent TEXT, status TEXT NOT NULL DEFAULT '待访问', filtered INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(scope,url)
        )""")
        for index, value in enumerate(seeds):
            url = _page_url(value, hosts)
            if url:
                _enqueue(db, scope, url, f"{index:05d}", 0, None)
    deferred = set()
    while True:
        tasks = store.rows("SELECT * FROM dfs_jobs WHERE scope=? AND status='待访问' ORDER BY rank", (scope,))
        job = next((task for task in tasks if urlsplit(task["url"]).hostname not in deferred), None)
        if job is None:
            break
        url = job["url"]
        parts = urlsplit(url)
        host = parts.hostname
        try:
            response = access.fetch(url, f"https://{host}")
        except StopHost as exc:
            deferred.add(host)
            if str(exc) not in {"本轮请求预算已用完", "网站已暂停", "robots 间隔超过本轮等待预算"}:
                with db:
                    db.execute("UPDATE dfs_jobs SET status=? WHERE scope=? AND url=?", (str(exc), scope, url))
            continue

        reason = classify(response)
        if reason != "正常" or "html" not in response.content_type:
            status = reason if reason != "正常" else "响应不是网页"
            with db:
                db.execute("UPDATE dfs_jobs SET status=? WHERE scope=? AND url=?", (status, scope, url))
            if response.code is None or response.code >= 500:
                deferred.add(host)
            continue

        html = response.text
        if renderer:
            try:
                html = renderer(url, html)
            except RuntimeError as exc:
                # 暂停本轮站点，任务保留待访问。修复浏览器后可用原配置续跑。
                deferred.add(host)
                print(str(exc))
                continue
        page = parse_page(html, url)
        children = {}
        filtered = 0
        for anchor in page.anchors:
            target = _page_url(anchor.href, hosts)
            if target and target != url:
                children.setdefault(target, None)
            elif not target and urlsplit(anchor.href).hostname not in hosts:
                filtered += 1
        doc = parse_article(html, url)
        if ARTICLE_PATH.fullmatch(parts.path) or doc.body or doc.embedded_pdfs:
            store.capture_dfs_article(url, job["parent"], response, doc)

        with db:
            if job["depth"] < max_depth:
                for i, child in enumerate(list(children)[:max_children]):
                    _enqueue(db, scope, child, f"{job['rank']}.{i:05d}", job["depth"] + 1, url)
            db.execute("UPDATE dfs_jobs SET status='已访问',filtered=? WHERE scope=? AND url=?",
                       (filtered, scope, url))
    return store.rows("""SELECT url,depth,parent,status,filtered FROM dfs_jobs
                         WHERE scope=? AND status<>'待访问' ORDER BY rank""", (scope,))
