"""将三个官网栏目的实际分页和正文交给持久队列。"""

from dataclasses import dataclass
from urllib.parse import urlsplit

from .access import StopHost, classify
from .parse import list_links, parse_article


@dataclass(frozen=True)
class Source:
    name: str
    url: str

    @property
    def origin(self):
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc}"


PILOT_SOURCES = (
    Source("本科招生网通知公告", "https://zs.ccnu.edu.cn/bkzn/tzgg.htm"),
    Source("研究生院硕士招生", "https://gs.ccnu.edu.cn/zsgz/ssyjs.htm"),
    Source("本科生院通知公告", "https://jwc.ccnu.edu.cn/index/tzgg.htm"),
)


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
