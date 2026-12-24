"""手动小范围试采。按栏目采集样本，或按深度遍历站内链接并按需渲染离线页面。"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .access import StopHost, classify
from .links import _page_url
from .parse import list_links, parse_article, parse_page

ARTICLE_PATH = re.compile(r"/info/\d+/\d+\.htm$")


@dataclass(frozen=True)
class Source:
    name: str
    url: str

    @property
    def origin(self):
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc}"


def _capture_job(store, access, source, job):
    try:
        response = access.fetch(job["url"], source.origin)
    except StopHost as exc:
        reason = str(exc)
        if reason in {"robots 禁止", "HTTP 401", "HTTP 403", "HTTP 429", "验证码", "需要登录", "访问受限"}:
            store.outcome(job["url"], reason)
        else:
            store.outcome(job["url"], "待处理", reason)
        return False

    outcome = classify(response)
    if outcome != "正常":
        # 服务器繁忙和网络故障留给下次显式续跑。当前轮停止该来源，避免连续请求。
        transient = response.code is None or response.code >= 500
        store.outcome(job["url"], "待处理" if transient else outcome, outcome)
        return not transient
    if "html" not in response.content_type:
        store.outcome(job["url"], "响应不是网页")
    elif job["kind"] == "list":
        articles, next_page = list_links(response.text, job["url"], source.url)
        depth, parent = job["depth"], job["url"]
        new = [(url, source.name, "article", depth, index, parent) for index, url in enumerate(articles)]
        # 把下一页排到正文之前。两个列表中的每组正文随后按组内顺序交叉取样。
        if next_page and depth == 0:
            new.append((next_page, source.name, "list", 1, 0, parent))
        store.capture(job, response, jobs=new, problem="" if articles else "未识别到栏目正文链接")
    else:
        doc = parse_article(response.text, job["url"])
        problem = "" if doc.title and doc.body else (
            "正文为内嵌 PDF" if doc.embedded_pdfs else "未识别到正文"
        )
        store.capture(job, response, doc=doc, problem=problem)
    return True


def crawl(store, sources, access, *, per_source_articles=12):
    """每轮按来源串行执行，设定样本上限并保存剩余任务。"""

    for source in sources:
        store.seed(source.url, source.name)
        if store.is_paused(urlsplit(source.url).hostname):
            continue
        attempts = 0
        while True:
            listing = store.job(source.name, "list")
            job = listing or (store.job(source.name, "article") if attempts < per_source_articles else None)
            if not job:
                break
            if job["kind"] == "article":
                attempts += 1
            if not _capture_job(store, access, source, job):
                break


# 深度遍历使用独立的队列和范围标识。可选的浏览器只处理已经下载的 HTML。
def _enqueue(db, scope, url, rank, depth, parent):
    # 字符串前缀表达 DFS 树位置。已经排队的页面通过更靠前的支路发现时，更新其访问顺序。
    db.execute("""
        INSERT INTO dfs_jobs(scope,url,`rank`,depth,parent) VALUES(%s,%s,%s,%s,%s) AS incoming
        ON DUPLICATE KEY UPDATE
          depth=IF(dfs_jobs.status='待访问' AND incoming.`rank`<dfs_jobs.`rank`,incoming.depth,dfs_jobs.depth),
          parent=IF(dfs_jobs.status='待访问' AND incoming.`rank`<dfs_jobs.`rank`,incoming.parent,dfs_jobs.parent),
          `rank`=IF(dfs_jobs.status='待访问',LEAST(dfs_jobs.`rank`,incoming.`rank`),dfs_jobs.`rank`)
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
        for index, value in enumerate(seeds):
            url = _page_url(value, hosts)
            if url:
                _enqueue(db, scope, url, f"{index:05d}", 0, None)
    deferred = set()
    while True:
        tasks = store.rows("SELECT * FROM dfs_jobs WHERE scope=%s AND status='待访问' ORDER BY `rank`", (scope,))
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
                    db.execute("UPDATE dfs_jobs SET status=%s WHERE scope=%s AND url=%s", (str(exc), scope, url))
            continue

        reason = classify(response)
        if reason != "正常" or "html" not in response.content_type:
            status = reason if reason != "正常" else "响应不是网页"
            with db:
                db.execute("UPDATE dfs_jobs SET status=%s WHERE scope=%s AND url=%s", (status, scope, url))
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
            db.execute("UPDATE dfs_jobs SET status='已访问',filtered=%s WHERE scope=%s AND url=%s",
                       (filtered, scope, url))
    return store.rows("""SELECT url,depth,parent,status,filtered FROM dfs_jobs
                         WHERE scope=%s AND status<>'待访问' ORDER BY `rank`""", (scope,))


def render_dom(url, html):
    """浏览器在独立进程中运行。超时或依赖缺失时把错误返回给采集队列。"""

    script = Path(__file__).with_name("render_dom.cjs")
    try:
        result = subprocess.run(
            ["node", str(script)], input=json.dumps({"url": url, "html": html}),
            encoding="utf-8", capture_output=True, timeout=20, check=True,
        )
        return json.loads(result.stdout)["html"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        raise RuntimeError("无头浏览器渲染失败，请检查 Node.js、Playwright 和 Edge") from exc
