"""官网广度优先采集。按站点调度请求，从 MySQL 队列选取页面并持久化结果。"""

import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import urljoin, urlsplit

from ccnu_app.config import MAX_CRAWL_WORKERS

from .access import PAUSE_REASONS, Response, Robots, classify, send_http
from .links import ARTICLE, _page_url, children_of, crawl_page_url, read_sitemap
from .parse import parse_article, parse_page


def expand(store, seeds, target, *, workers=6, interval=2, budget=2000, max_per_host=70,
           max_depth=8, send=send_http, progress=None, check_space=None, skip_hosts=(),
           global_interval=0.5, site_breadth=False, refresh_lists=False):
    """按层级采集，初始库可按站单独推进。达到可检索条数后保留剩余队列。"""

    if target < 1 or not 1 <= workers <= MAX_CRAWL_WORKERS:
        raise ValueError(f"目标须为正数，并行站点数须在 1 到 {MAX_CRAWL_WORKERS} 之间")
    allowed = {urlsplit(url).hostname for url, _ in seeds}
    seed_urls = tuple(url for url, _ in seeds)
    with store.db:
        for url, source in seeds:
            _enqueue(store, url, source, 0, "seed")
        if refresh_lists and allowed:
            # 初次建库后网站首页和浅层栏目已标记完成。周期任务必须回访这些入口才能发现新文章。
            # 保留历史正文及其他任务状态，停站、robots 和请求预算仍由 Network 执行。
            # 轮转回访，防止每轮浅层栏目挤满预算。新任务和真正的文章复查均保留请求名额。
            available = tuple(sorted(allowed - {p["host"] for p in store.pauses()}))
            marks = ",".join("%s" for _ in available)
            if available:
                seed_marks = ",".join("%s" for _ in seed_urls)
                # 条件和绑定参数一起声明，避免通过解析 SQL 猜测参数的个数。
                for condition, extra, cap in (
                    (f"kind='seed' AND (depth>0 OR b.url IN ({seed_marks}))", seed_urls, max(1, budget // 5)),
                    ("kind='list' AND depth=1", (), max(1, budget // 4)),
                    ("kind='article' AND COALESCE(c.checked,0)<%s", (int(time.time()) - 86400,), max(1, budget // 5)),
                ):
                    params = (*available, *extra, cap)
                    ids = store.db.execute(f"""SELECT b.id FROM bfs_jobs b LEFT JOIN bfs_checks c ON b.id=c.job_id
                        WHERE b.host IN ({marks}) AND {condition}
                        AND status IN ('已展开栏目','已入库','已更新','复用已收录','正文重复或不足','已有附件入口')
                        ORDER BY COALESCE(c.checked,0),b.id LIMIT %s""", params)
                    store.db.executemany("UPDATE bfs_jobs SET status='待采' WHERE id=%s", ((r[0],) for r in ids))
                # 全量建库仍采用单轮一次重试。定时回访在新周期解除上轮瞬时失败的永久标记。
                store.db.execute(f"""UPDATE bfs_jobs SET status='待采' WHERE host IN ({marks})
                    AND (status='连接异常' OR status REGEXP '^HTTP 5[0-9][0-9]$' OR
                         status='robots 未取得（连接异常）' OR status REGEXP '^robots 未取得（HTTP 5[0-9][0-9]）$')""",
                    available)
    count = document_count(store)
    last_progress = count
    layers = Counter()
    processed = 0

    def remaining():
        # 每完成一篇都要按最新的计数调整剩余请求量，避免并行取回超过目标的网页。
        return target - count

    def sitemaps(job, locations):
        if max_depth is None:
            _enqueue_sitemaps(store, job, locations)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        network = Network(store, pool, send, interval, workers, budget, max_per_host,
                          global_interval=min(global_interval, interval))
        network.deferred = ({row["host"] for row in store.pauses()} | set(skip_hosts)) & allowed
        while count < target:
            hosts = sorted(allowed - network.deferred)
            if not hosts or network.finished >= budget:
                break
            tasks = _frontier(store, hosts, max_depth, site_breadth, seed_urls)
            if not tasks:
                break
            depth = tasks[0]["depth"]
            uncached = []
            for job in tasks:
                revisit = refresh_lists and (job["kind"] == "article" or
                                             (job["depth"] <= 1 and job["kind"] in ("seed", "list")))
                job["revisit"] = revisit
                cached = None if revisit else _cache(store, job["url"])
                if cached is None:
                    uncached.append(job)
                else:
                    if check_space and processed % 25 == 0:
                        check_space()
                    count += _finish(store, job, cached, "正常", allowed, max_depth)
                    processed += 1
                    layers[job["depth"]] += 1
                    if count >= target:
                        break
            if count < target and uncached:
                for job, response, state in network.layer(uncached, remaining, sitemaps):
                    if check_space and processed % 25 == 0:
                        check_space()
                    count += _finish(store, job, response, state, allowed, max_depth)
                    processed += 1
                    layers[job["depth"]] += 1
                    if progress and (count >= last_progress + 50 or (check_space and processed % 100 == 0)):
                        progress(count, job["depth"], network.finished)
                        last_progress = count
            if progress:
                progress(count, depth, network.finished)
    return {"records": count, "requests": network.finished, "layers": dict(layers),
            "deferred_hosts": sorted(network.deferred)}


def requeue_transient_failures(store, seeds):
    """连接异常和 5xx 各重试一次。站点访问限制继续由停站表管理。"""

    allowed = {urlsplit(url).hostname for url, _ in seeds}
    seed_urls = {url for url, _ in seeds}
    hosts = set()
    with store.db:
        rows = store.db.execute("""
            SELECT id,host,kind,depth,url FROM bfs_jobs
            WHERE (status='连接异常' OR status REGEXP '^HTTP 5[0-9][0-9]$'
                   OR status='robots 未取得（连接异常）' OR status REGEXP '^robots 未取得（HTTP 5[0-9][0-9]）$')
              AND host NOT IN (SELECT host FROM host_pauses)
              AND id NOT IN (SELECT job_id FROM bfs_retries)
        """).fetchall()
        for job_id, host, kind, depth, url in rows:
            if host in allowed and (depth > 0 or kind != "seed" or url in seed_urls):
                store.db.execute("INSERT INTO bfs_retries VALUES(%s)", (job_id,))
                store.db.execute("UPDATE bfs_jobs SET status='待采' WHERE id=%s", (job_id,))
                hosts.add(host)
    return hosts


def document_count(store):
    return store.db.execute("SELECT COUNT(*) FROM search_records_with_attachments_v2").fetchone()[0]


def _enqueue(store, url, source, depth, kind, parent=None):
    # 优先按首次发现的最浅层保留父页面。相同链接不会反复提交。
    store.db.execute(
        """INSERT IGNORE INTO bfs_jobs(url,host,source,depth,kind,parent) VALUES(%s,%s,%s,%s,%s,%s)""",
        (url, urlsplit(url).hostname, source, depth, kind, parent),
    )


def _cache(store, url):
    row = store.db.execute("SELECT html FROM pages WHERE url=%s", (url,)).fetchone()
    return Response(200, "text/html", row[0]) if row else None


def _finish(store, job, response, state, hosts, max_depth):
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
                existing = store.db.execute("SELECT 1 FROM web_documents WHERE url=%s", (url,)).fetchone()
                if existing:
                    updated = store.refresh_article(url, response, doc) if job.get("revisit") else False
                    state = "已更新" if updated else "复用已收录"
                elif doc.title.strip() and doc.body.strip():
                    # 正文长度和跨 URL 去重交给质量初筛，避免极短公告或附有不同文件的同文公告提前丢失。
                    store.capture_article(url, job["parent"], response, doc, job["source"], job["depth"])
                    state = "已入库"
                elif doc.attachments or doc.embedded_pdfs:
                    # 保留无正文通知的附件关系，供浏览器按父通知下载。
                    store.capture_article(url, job["parent"], response, doc, job["source"], job["depth"],
                                          problem="正文为内嵌 PDF" if doc.embedded_pdfs else "未识别到正文")
                    state = "已有附件入口"
                else:
                    state = "正文重复或不足"
            else:
                state = "已展开栏目"
    with store.db:
        if max_depth is None or job["depth"] < max_depth:
            for address, kind in discovered.items():
                _enqueue(store, address, job["source"], job["depth"] + 1, kind, url)
        if job.get("revisit"):
            store.db.execute("REPLACE INTO bfs_checks VALUES(%s,%s)", (job["id"], int(time.time())))
        store.db.execute("UPDATE bfs_jobs SET status=%s,external_links=%s WHERE id=%s",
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


def _frontier(store, hosts, max_depth, site_breadth, seed_urls):
    """取一批待采任务，初始库允许各站独立按浅层优先的顺序推进。"""

    scope = "host IN (" + ",".join("%s" for _ in hosts) + ") AND status='待采'"
    parameters = list(hosts)
    # 同一域名可以保留其他栏目。只跳过已移除的入口任务，保留旧队列和正文以便重新添加后续跑。
    # 同站重定向会继承父任务的 kind，只有第 0 层的 seed 才代表 YAML 里的独立入口。
    if seed_urls:
        scope += " AND (depth>0 OR kind<>'seed' OR url IN (" + ",".join("%s" for _ in seed_urls) + "))"
        parameters.extend(seed_urls)
    else:
        scope += " AND (depth>0 OR kind<>'seed')"
    if max_depth is not None:
        scope += " AND depth<=%s"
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
    return store.rows(f"SELECT * FROM bfs_jobs WHERE {scope} AND depth=%s ORDER BY id", (*parameters, depth))


# 每个主机最多一个在途请求。请求间隔、暂停清单和预算在一次遍历期间共享。
class Network:
    def __init__(self, store, pool, sender, interval, workers, budget, max_per_host, *, global_interval):
        self.store = store
        self.pool = pool
        self.sender = sender
        self.interval = interval
        self.global_interval = global_interval
        self.workers = workers
        self.budget = budget
        self.max_per_host = max_per_host
        self.rules = {}
        self.finished = 0
        self.deferred = set()
        self.last_sent = store.last_request()
        self.by_host = {}
        self.counts = {}

    def layer(self, tasks, max_open, on_sitemaps=None):
        """处理同一深度的队列。生成结果时释放调度位，并允许调用方立即落盘。"""

        grouped = {}
        for task in tasks:
            host = urlsplit(task["url"]).hostname
            grouped.setdefault(host, deque()).append(task)
        active = {}
        while grouped or active:
            for host in tuple(grouped):
                queue = grouped[host]
                if not queue or host in self.deferred:
                    del grouped[host]
                    continue
                if self.max_per_host is not None and self.counts.get(host, 0) >= self.max_per_host:
                    self.deferred.add(host)
                    continue
                if self.finished + len(active) >= self.budget:
                    continue
                if len(active) >= min(self.workers, max_open()) or host in active:
                    continue
                job = queue[0]
                origin = "https://" + host
                rules = self.rules.get(host)
                parts = urlsplit(job["url"])
                path = parts.path + (f"?{parts.query}" if parts.query else "")
                if rules and not rules.allows(path):
                    queue.popleft()
                    yield job, None, "robots 禁止"
                    continue
                elapsed = time.time()
                # 恢复时读取该站最近一次请求。内存已有记录时直接复用，减少调度循环中的数据库查询。
                if host not in self.by_host:
                    self.by_host[host] = self.store.last_request(host)
                last = self.by_host[host]
                if elapsed < max(last + max(self.interval, rules.delay if rules else 0),
                                 self.last_sent + self.global_interval):
                    continue
                address = job["url"] if rules else origin + "/robots.txt"
                if rules:
                    queue.popleft()
                ident = self.store.record_request(host, address)
                self.last_sent = self.by_host[host] = time.time()
                self.counts[host] = self.counts.get(host, 0) + 1
                active[host] = (self.pool.submit(self.sender, address), ident, address, job, bool(rules))
            if active:
                done, _ = wait([entry[0] for entry in active.values()], timeout=0.18,
                               return_when=FIRST_COMPLETED)
                for host, (future, ident, address, job, content) in list(active.items()):
                    if future not in done:
                        continue
                    del active[host]
                    response = future.result()
                    self.finished += 1
                    state = classify(response)
                    pause = (host, address, state, response.retry_after) if state in PAUSE_REASONS else None
                    self.store.record_response(ident, response.code, state, pause)
                    if not content:
                        if response.code in {404, 410}:
                            self.rules[host] = Robots("")
                            continue
                        if state == "正常" and "html" not in response.content_type:
                            self.rules[host] = Robots(response.text)
                            if self.rules[host].delay <= 60:
                                if on_sitemaps:
                                    on_sitemaps(job, self.rules[host].sitemaps)
                                continue
                        grouped[host].popleft()
                        self.deferred.add(host)
                        detail = "服务器返回网页或等待间隔过长" if state == "正常" else state
                        yield job, None, state if pause else f"robots 未取得（{detail}）"
                    else:
                        if pause or response.code is None or response.code >= 500:
                            self.deferred.add(host)
                        yield job, response, state
            elif max_open() <= 0 or self.finished >= self.budget:
                break
            elif grouped:
                time.sleep(0.15)
