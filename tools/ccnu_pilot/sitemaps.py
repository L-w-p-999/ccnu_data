"""从官网实际声明的站点地图读取同站公开网页和子地图。"""

from urllib.parse import urlsplit
from xml.etree import ElementTree

from .dfs import _page_url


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
