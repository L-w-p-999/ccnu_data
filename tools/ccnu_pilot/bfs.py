"""在现有知识库上按全局层级扩充公开官网正文。"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import re
from urllib.parse import urljoin, urlsplit

from ccnu_registry.html_extractors import parse_page

from .access import Response, send_http
from .bfs_links import ARTICLE, children_of, crawl_page_url, select_seeds
from .bfs_network import Network
from .dfs import _page_url
from .parse import parse_article
from .sitemaps import read_sitemap
from .site_routes import KNOWN_HOSTS

QUEUE = """
CREATE TABLE IF NOT EXISTS bfs_jobs (
    id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, host TEXT NOT NULL,
    source TEXT NOT NULL, depth INTEGER NOT NULL, kind TEXT NOT NULL,
    parent TEXT, status TEXT NOT NULL DEFAULT '待采', external_links INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS bfs_frontier ON bfs_jobs(status,depth,id);
"""


def document_count(store):
    return store.db.execute("SELECT COUNT(*) FROM search_records_with_attachments_v2").fetchone()[0]


def _fingerprint(body):
    return sha256(re.sub(r"\s+", "", body).encode()).digest()


def _enqueue(store, url, source, depth, kind, parent=None):
    # 优先按首次发现的最浅层保留父页面。相同链接不会反复提交。
    store.db.execute(
        """INSERT OR IGNORE INTO bfs_jobs(url,host,source,depth,kind,parent) VALUES(?,?,?,?,?,?)""",
        (url, urlsplit(url).hostname, source, depth, kind, parent),
    )


def _cache(store, url):
    row = store.db.execute("SELECT html FROM pages WHERE url=?", (url,)).fetchone()
    return Response(200, "text/html", row[0]) if row else None


def _finish(store, job, response, state, hosts, fingerprints, max_depth):
    url = job["url"]
    discovered = {}
    external = 0
    if response is not None and response.code in {301, 302, 303, 307, 308} and response.location:
        try:
            address = urljoin(url, response.location)
            target = crawl_page_url(address, job["host"]) if max_depth is None else _page_url(address, {job["host"]})
        except ValueError:
            target = None
        if target and target != url:
            discovered[target] = job["kind"]
            state = f"{state} 已登记同站目标"
    elif state == "正常" and response is not None:
        if job["kind"] == "sitemap":
            entries = read_sitemap(response.text, job["host"])
            discovered = entries or {}
            state = "已展开站点地图" if entries is not None else "站点地图格式不支持"
        elif "html" not in response.content_type:
            state = "非 HTML"
        else:
            page = parse_page(response.text, url)
            discovered, external = children_of(page, url, hosts, site_routes=max_depth is None)
            is_article = job["kind"] == "article" or ARTICLE.fullmatch(urlsplit(url).path)
            doc = parse_article(response.text, url, page=page) if is_article or max_depth is None else None
            if is_article or (doc and doc.body):
                existing = store.db.execute("SELECT 1 FROM documents WHERE url=?", (url,)).fetchone()
                digest = _fingerprint(doc.body)
                if existing:
                    state = "复用已收录"
                elif doc.title and len(re.sub(r"\s+", "", doc.body)) >= 40 and digest not in fingerprints:
                    store.capture_article(url, job["parent"], response, doc, job["source"], job["depth"])
                    fingerprints.add(digest)
                    state = "已入库"
                elif doc.attachments or doc.embedded_pdfs:
                    # 保留无正文通知的附件关系，供浏览器按父通知下载。
                    store.capture_article(url, job["parent"], response, doc, job["source"], job["depth"],
                                          problem="正文重复或不足")
                    state = "已有附件入口"
                else:
                    state = "正文重复或不足"
            else:
                state = "已展开栏目"
    with store.db:
        if max_depth is None or job["depth"] < max_depth:
            for address, kind in discovered.items():
                _enqueue(store, address, job["source"], job["depth"] + 1, kind, url)
        store.db.execute("UPDATE bfs_jobs SET status=?,external_links=? WHERE id=?",
                         (state, external, job["id"]))
    return int(state == "已入库")


def _enqueue_sitemaps(store, job, locations):
    # 站点地图地址来自该站 robots.txt，仍须纳入同一队列并经过访问规则。
    with store.db:
        for location in locations:
            try:
                url = _page_url(urljoin(f"https://{job['host']}/robots.txt", location), {job["host"]})
            except ValueError:
                continue
            if url:
                _enqueue(store, url, job["source"], job["depth"] + 1, "sitemap", job["url"])


def _frontier(store, hosts, max_depth, site_breadth):
    """取一批待采任务，初始库允许各站独立按浅层优先的顺序推进。"""

    scope = "host IN (" + ",".join("?" for _ in hosts) + ") AND status='待采'"
    parameters = list(hosts)
    if max_depth is not None:
        scope += " AND depth<=?"
        parameters.append(max_depth)
    if site_breadth:
        # 每站只选该站当前最浅的一层，每次最多 16 页。短批可以及早发现新的页面，
        # 也避免其他站点任务耗尽后，串行等待一个站点处理完同层上千个目录地址。
        return store.rows(f"""
            WITH frontier AS (
                SELECT *,MIN(depth) OVER(PARTITION BY host) AS first_depth,
                       ROW_NUMBER() OVER(PARTITION BY host ORDER BY depth,id) AS next_row
                FROM bfs_jobs WHERE {scope}
            )
            SELECT * FROM frontier WHERE depth=first_depth AND next_row<=16 ORDER BY depth,id
        """, parameters)
    depth = store.db.execute(f"SELECT MIN(depth) FROM bfs_jobs WHERE {scope}", parameters).fetchone()[0]
    if depth is None:
        return []
    return store.rows(f"SELECT * FROM bfs_jobs WHERE {scope} AND depth=? ORDER BY id", (*parameters, depth))


def expand(store, seeds, target, *, workers=6, interval=2, budget=2000, max_per_host=70,
           max_depth=8, send=send_http, progress=None, check_space=None, skip_hosts=(),
           global_interval=0.5, site_breadth=False):
    """按层级采集，初始库可按站单独推进。达到可检索条数后保留剩余队列。"""

    if target < 1 or not 1 <= workers <= 12:
        raise ValueError("目标须为正数，并行站点数须在 1 到 12 之间")
    store.db.executescript(QUEUE)
    store.db.execute("CREATE INDEX IF NOT EXISTS requests_host_time ON requests(host,started)")
    allowed = {urlsplit(url).hostname for url, _ in seeds}
    with store.db:
        for url, source in seeds:
            _enqueue(store, url, source, 0, "seed")
    fingerprints = {_fingerprint(row[0]) for row in store.db.execute("SELECT body FROM documents")}
    count = document_count(store)
    last_progress = count
    layers = Counter()
    processed = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        network = Network(store, pool, send, interval, workers, budget, max_per_host,
                          global_interval=min(global_interval, interval))
        network.deferred = ({row["host"] for row in store.pauses()} | set(skip_hosts)) & allowed
        while count < target:
            hosts = sorted(allowed - network.deferred)
            if not hosts or network.finished >= budget:
                break
            tasks = _frontier(store, hosts, max_depth, site_breadth)
            if not tasks:
                break
            depth = tasks[0]["depth"]
            uncached = []
            for job in tasks:
                cached = _cache(store, job["url"])
                if cached is None:
                    uncached.append(job)
                else:
                    if check_space and processed % 25 == 0:
                        check_space()
                    count += _finish(store, job, cached, "正常", allowed, fingerprints, max_depth)
                    processed += 1
                    layers[job["depth"]] += 1
                    if count >= target:
                        break
            if count < target and uncached:
                def sitemaps(job, locations):
                    if max_depth is None:
                        _enqueue_sitemaps(store, job, locations)

                for job, response, state in network.layer(uncached, lambda: target - count, sitemaps):
                    if check_space and processed % 25 == 0:
                        check_space()
                    count += _finish(store, job, response, state, allowed, fingerprints, max_depth)
                    processed += 1
                    layers[job["depth"]] += 1
                    if progress and (count >= last_progress + 50 or (check_space and processed % 100 == 0)):
                        progress(count, job["depth"], network.finished)
                        last_progress = count
            if progress:
                progress(count, depth, network.finished)
    return {"records": count, "requests": network.finished, "layers": dict(layers),
            "deferred_hosts": sorted(network.deferred)}


def refresh_earlier_listings(store):
    """旧版只发现部分栏目链接。扩采时回扫这些页面一次，原队列继续保留。"""

    store.db.executescript(QUEUE)
    with store.db:
        store.db.execute("CREATE TABLE IF NOT EXISTS bfs_migrations(name TEXT PRIMARY KEY)")
        cursor = store.db.execute("INSERT OR IGNORE INTO bfs_migrations VALUES('discover_more_listings')")
        if cursor.rowcount:
            store.db.execute("UPDATE bfs_jobs SET status='待采' WHERE status='已展开栏目'")
        cursor = store.db.execute("INSERT OR IGNORE INTO bfs_migrations VALUES('discover_verified_site_routes')")
        if cursor.rowcount:
            hosts = sorted(KNOWN_HOSTS)
            placeholders = ",".join("?" for _ in hosts)
            # 只回扫新增路由对应的站点。已有站群正文及站点暂停状态仍留在原表。
            store.db.execute(
                f"""UPDATE bfs_jobs SET status='待采' WHERE host IN ({placeholders})
                    AND status IN ('已展开栏目','正文重复或不足','已入库','复用已收录')""", hosts,
            )
        cursor = store.db.execute("INSERT OR IGNORE INTO bfs_migrations VALUES('verified_notice_bodies')")
        if cursor.rowcount:
            # 仅重试新版能提取正文的公告和简介页，原有站点、停站表和附件记录沿用。
            store.db.execute("""
                UPDATE bfs_jobs SET status='待采'
                WHERE (host IN ('career.ccnu.edu.cn','lsh.ccnu.edu.cn','zgjds.ccnu.edu.cn')
                       OR (host='zb.ccnu.edu.cn' AND url LIKE '%/portal/documentView.do?%'))
                  AND status IN ('已展开栏目','正文重复或不足')
            """)
        cursor = store.db.execute("INSERT OR IGNORE INTO bfs_migrations VALUES('faculty_profile_bodies')")
        if cursor.rowcount:
            # 早先把个人首页标记为缺正文的任务已经完成过链接发现，本次补采该页正文。
            store.db.execute("""
                UPDATE bfs_jobs SET status='待采'
                WHERE host='faculty.ccnu.edu.cn' AND kind='article' AND status='正文重复或不足'
            """)


def requeue_transient_failures(store, seeds):
    """连接异常和 5xx 各重试一次。站点访问限制继续由停站表管理。"""

    allowed = {urlsplit(url).hostname for url, _ in seeds}
    hosts = set()
    with store.db:
        store.db.execute("""CREATE TABLE IF NOT EXISTS bfs_retries (
            job_id INTEGER PRIMARY KEY REFERENCES bfs_jobs(id)
        )""")
        rows = store.db.execute("""
            SELECT id,host FROM bfs_jobs
            WHERE (status='连接异常' OR status GLOB 'HTTP 5[0-9][0-9]'
                   OR status='robots 未取得（连接异常）' OR status GLOB 'robots 未取得（HTTP 5[0-9][0-9]）')
              AND host NOT IN (SELECT host FROM host_pauses)
              AND id NOT IN (SELECT job_id FROM bfs_retries)
        """).fetchall()
        for job_id, host in rows:
            if host in allowed:
                store.db.execute("INSERT INTO bfs_retries VALUES(?)", (job_id,))
                store.db.execute("UPDATE bfs_jobs SET status='待采' WHERE id=?", (job_id,))
                hosts.add(host)
    return hosts
