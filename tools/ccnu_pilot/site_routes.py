"""已从官网页面核实的公开栏目和正文路由。"""

import re
from urllib.parse import parse_qsl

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
KNOWN_HOSTS = {f"{name}.ccnu.edu.cn" for name in (*ROUTES, "ebd", "lsh")}


def site_name(host):
    return host.removesuffix(".ccnu.edu.cn") if host and host.endswith(".ccnu.edu.cn") else ""


def _valid_query(site, path, query):
    """只接收读页面的参数组合，排除重复键及与已知公开路由无关的参数。"""

    pairs = parse_qsl(query, keep_blank_values=True)
    fields = dict(pairs)
    if len(pairs) != len(fields):
        return False
    digits = lambda key: bool(re.fullmatch(r"[0-9]{1,15}", fields.get(key, "")))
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
