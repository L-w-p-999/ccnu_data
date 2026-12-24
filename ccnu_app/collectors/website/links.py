"""官网链接规则。配置校验、手动选站和页面发现共用同一套域名、路径及栏目规则。"""

import re
from urllib.parse import parse_qsl, urlsplit
from xml.etree import ElementTree

# 每个站点只识别其公开页面实际使用的路径。带参数的页面另外校验参数名和值。
ROUTES = {
    "ipng": (r"/home/r_page", r"/home/details"),
    "icrs": (r"/base/(?:index|r_page)", r"/base/details"),
    "zb": (r"/topic/Procurement\.jsp", r"/(?:viewer|portal/documentView)\.do"),
    "cta-wh": (r"/(?:index|about|newlist2?|researchteam|lab)\.jsp", r"/newsshow\.jsp"),
    "faculty": (r"/(?:index|search|units|about|talent|update|list|kyxm_list)\.jsp", r"/[\w-]+/(?:zh_CN|en)/index\.htm"),
    "nsc3": (r"/(?:index|jjy|list2)\.jsp", r"/content\.jsp"),
    "nlp": (r"/(?:newsList|conferenceList|academicList|albumShow_list|file_list)(?:/\d+)?/?",
            r"/(?:news|conference|academic|introduction)/\d+/?"),
    "xyh": (r"/category/\d+/p\d+/?", r"/article/\d+(?:/preview)?/?"),
    "jjh": (r"/category/\d+/p\d+/?", r"/(?:jjh/)?article/\d+(?:/preview)?/?"),
    "psylab": (r"/Information/Index/\d+/?", r"/Information/Details/\d+/?"),
    "career": (r"/news/index/tag/tzgg/?", r"/news/view/(?:aid/\d+/tag/tzgg|tag/fwzn)/?"),
    "vlab": (r"/[a-z]{2,12}/", r"/[a-z]{2,12}/\d{14}/?"),
    "zgjds": (r"/index\.htm", r"(?!)"),
}

# 正文容器按站点启用，防止其他站点的导航块或边栏被误作正文。
BODY_CLASSES = {
    "ipng": {"article"}, "icrs": {"article"}, "nlp": {"article"},
    "xyh": {"article"}, "jjh": {"article"}, "psylab": {"tx-gray-600"},
    "vlab": {"right_article_body"}, "career": {"share-details"},
    "lsh": {"index_intro_con_r"},
    "faculty": {"introbox", "home3"},
}
ENGLISH_LIST_LABEL = re.compile(
    r"\b(?:news|events|about|overview|admissions|academics|research|people|faculty|next|more)\b", re.I
)

# 配置校验先排除非网页地址，发现子链接时再区分正文、列表和翻页入口。
NON_HTML_PATH = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|png|jpe?g|gif|svg|zip|rar|css|js)/?$", re.I)

ARTICLE = re.compile(r"/(?:info/\d+/\d+|20\d{2}/\d{4}/c\d+a\d+/page)\.s?html?$", re.I)
LIST_LABEL = re.compile(
    r"通知|公告|公示|新闻|时讯|要闻|动态|工作简报|政策|制度|规定|办法|办事指南|招生|"
    r"培养|科研|学术|校园|下载|信息公开|资料|就业|招标|采购|首页|下页|下一页|末页|尾页|更多|全部|历年|"
    r"概况|介绍|简介|机构|教师|师资|团队|实验室|课程|教学|历史|成果|服务|办事|联系"
)
PAGINATION = re.compile(r"(?:/|_)\d+\.(?:s?html?|shtml)$", re.I)


def site_name(host):
    return host.removesuffix(".ccnu.edu.cn") if host and host.endswith(".ccnu.edu.cn") else ""


def _valid_query(site, path, query):
    """只接收读页面的参数组合，排除重复键及与已知公开路由无关的参数。"""

    pairs = parse_qsl(query, keep_blank_values=True)
    fields = dict(pairs)
    if len(pairs) != len(fields):
        return False

    def digits(key):
        return bool(re.fullmatch(r"[0-9]{1,15}", fields.get(key, "")))

    if site in {"ipng", "icrs"}:
        key = "id" if path.endswith("/details") else "tid"
        return fields.keys() == {key} and digits(key)
    if site == "zb":
        if path.lower() == "/viewer.do":
            return fields.keys() == {"id", "ver"} and digits("id") and digits("ver")
        return (fields.keys() == {"method", "id"} and fields["method"] == "view" and digits("id"))
    if site in {"cta-wh", "nsc3", "faculty"}:
        # 校园站群公开内容页使用数字栏目 ID、文章 ID 和明确的模板名。
        return (fields.keys() <= {"urltype", "wbtreeid", "wbnewsid"}
                and digits("wbtreeid") and ("wbnewsid" not in fields or digits("wbnewsid"))
                and ("urltype" not in fields or bool(re.fullmatch(
                    r"(?:news\.NewsContentUrl|tree\.TreeTempUrl)", fields["urltype"]
                ))))
    return False


def route_kind(parts):
    """返回已核实的栏目或正文类型。调用方仍用原有官网白名单校验主机。"""

    site = site_name(parts.hostname)
    patterns = ROUTES.get(site)
    if not patterns:
        return None
    for pattern, kind in zip(patterns, ("list", "article")):
        if re.fullmatch(pattern, parts.path, re.I):
            if parts.query and not _valid_query(site, parts.path.lower(), parts.query):
                return None
            return kind
    return None


def seed_scope(web_sources, requested: list[str]):
    """手动探查可指定已配置站点的栏目，默认只访问清单第一项，不自动扩大到其他站点。"""
    if not web_sources:
        raise ValueError("sources.web 为空，无法选择官网入口")
    available = {urlsplit(row["url"]).hostname for row in web_sources}
    seeds = requested or [web_sources[0]["url"]]
    hosts = {urlsplit(url).hostname for url in seeds}
    if not hosts <= available or any(urlsplit(url).scheme != "https" or not _page_url(url, hosts) for url in seeds):
        raise ValueError("种子须使用 sources.web 所列站点的公开 HTTPS 页面")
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


def select_seeds(rows, selected=None):
    """先校验配置，再按清单顺序选取入口。同一域名可以有多个不同的栏目路径。"""
    seeds = {}
    for index, row in enumerate(rows, 1):
        url = row.get("url", "")
        parts = urlsplit(url)
        host = parts.hostname or ""
        address = _page_url(url, {host})
        if (not address or not host.endswith(".ccnu.edu.cn") or parts.scheme != "https"
                or parts.fragment or re.search(r"\s", url)):
            raise ValueError(f"sources.web 第 {index} 项需要华师官网的公开 HTTPS 页面地址 url")
        if address in seeds:
            raise ValueError(f"sources.web 第 {index} 项的入口地址重复")
        seeds[address] = row["name"]

    if selected:
        allowed = set(selected)
        if not allowed.issubset(seeds):
            raise ValueError("BFS 种子需选择 sources.web 中的入口")
        return [(url, name) for url, name in seeds.items() if url in allowed]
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


def read_sitemap(text, host):
    """只处理站点地图标准的 loc 字段，拒绝带 DTD 的输入。"""

    if "<!DOCTYPE" in text.upper():
        return None
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None
    kind = root.tag.rsplit("}", 1)[-1]
    if kind not in {"urlset", "sitemapindex"}:
        return None
    children = {}
    sitemap = kind == "sitemapindex"
    member = "sitemap" if sitemap else "url"
    prefix = root.tag.removesuffix(kind)
    for location in root.findall(f"{prefix}{member}/{prefix}loc"):
        try:
            url = _page_url((location.text or "").strip(), {host})
        except ValueError:
            continue
        if url and (sitemap or _page_path(url)):
            children[url] = "sitemap" if sitemap else "list"
    return children


def _page_path(url):
    # XML、脚本和媒体资源可能和页面一起被列出。只保留网页路径。
    last = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1].lower()
    return "." not in last or last.endswith((".htm", ".html", ".shtml"))
