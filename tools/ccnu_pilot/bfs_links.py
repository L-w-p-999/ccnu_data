"""广度优先采集使用的官网种子和链接分类。"""

import re
from urllib.parse import urlsplit

from .dfs import _page_url
from .site_routes import ENGLISH_LIST_LABEL, route_kind

ARTICLE = re.compile(r"/(?:info/\d+/\d+|20\d{2}/\d{4}/c\d+a\d+/page)\.s?html?$", re.I)
LIST_LABEL = re.compile(
    r"通知|公告|公示|新闻|时讯|要闻|动态|工作简报|政策|制度|规定|办法|办事指南|招生|"
    r"培养|科研|学术|校园|下载|信息公开|资料|就业|招标|采购|首页|下页|下一页|末页|尾页|更多|全部|历年|"
    r"概况|介绍|简介|机构|教师|师资|团队|实验室|课程|教学|历史|成果|服务|办事|联系"
)
PAGINATION = re.compile(r"(?:/|_)\d+\.(?:s?html?|shtml)$", re.I)


def select_seeds(rows):
    """从台账取华师 HTTPS 公开入口。每个地址只加入一次。"""

    seeds = {}
    for row in rows:
        url = row["suggested_url"]
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (row["use"] == "公开内容入口" and host.endswith(".ccnu.edu.cn")
            and parts.scheme == "https" and not parts.fragment and _page_url(url, {host})):
            seeds.setdefault(_page_url(url, {host}), row["name"])
    return list(seeds.items())


def crawl_page_url(url, host):
    """白名单主页校验沿用原规则。查询参数仅允许已核实的同站内容路由。"""

    parts = urlsplit(url)
    if parts.query and route_kind(parts) and parts.hostname == host:
        base = _page_url(parts._replace(query="").geturl(), {host})
        return f"{base}?{parts.query}" if base else None
    return _page_url(url, {host})


def children_of(page, url, hosts, *, site_routes=False):
    """正文链接、相关栏目和真实分页参与队列。已审核的跨站首页各自作为种子。"""

    children = {}
    host = urlsplit(url).hostname
    filtered = 0
    for anchor in page.anchors:
        parts = urlsplit(anchor.href)
        if parts.hostname and parts.hostname not in hosts:
            filtered += 1
        address = crawl_page_url(anchor.href, host) if site_routes else _page_url(anchor.href, {host})
        if not address or address == url:
            continue
        path = parts.path
        kind = route_kind(parts) if site_routes else None
        if kind or ARTICLE.fullmatch(path):
            children[address] = kind or "article"
        elif re.fullmatch(r"/[\w/%.-]*\.s?html?|/[\w/%-]*/", path, re.I):
            label = anchor.text.strip(" >›»")
            if ("next" in anchor.attributes.get("rel", "").lower().split()
                or LIST_LABEL.search(label) or (label.isdigit() and PAGINATION.search(path))
                or (site_routes and host == "ebd.ccnu.edu.cn" and ENGLISH_LIST_LABEL.search(label))):
                children.setdefault(address, "list")
    return children, filtered
