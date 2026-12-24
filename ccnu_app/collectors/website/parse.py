"""解析华师站群的栏目分页、正文、表格及附件链接。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .links import BODY_CLASSES, site_name

_BODY = {"vsb_content", "vsb_content_2", "v_news_content", "vsbcontent-table-container"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_BLOCK = {"p", "div", "br", "li", "section", "h1", "h2", "h3", "h4", "tr", "table"}
_SKIP = {"style", "script", "noscript", "svg"}
_ATTACHMENT = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar)(?:$|\s|\?)", re.I)
_DATE = re.compile(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日|\b)")
_PDF_VIEWER = re.compile(r"""showVsbpdfIframe\(\s*["']([^"']+)["']""")


@dataclass(frozen=True)
class Anchor:
    """保留链接文字和原始属性，分页判断需要读取 rel 和标题。"""

    href: str
    text: str
    attributes: dict[str, str]


@dataclass(frozen=True)
class ParsedPage:
    """栏目发现和正文解析共享的页面信息。可见文本供发布日期定位使用。"""

    title: str
    anchors: list[Anchor]
    visible_text: str


def resolve_page_link(base_url: str, value: str) -> str | None:
    """官网可能把文件名写成非法主机地址，跳过单条坏链接，继续读取同页后续内容。"""
    try:
        return urljoin(base_url, value)
    except ValueError:
        return None


def _inline_text(parts: list[str], separator: str = "") -> str:
    return re.sub(r"\s+", " ", separator.join(parts)).strip()


class _PageParser(HTMLParser):
    """遍历整个页面的标题、链接和可见文本，正文区域另由 _BodyParser 识别。"""

    def __init__(self, url: str):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.anchors: list[Anchor] = []
        self.title_parts: list[str] = []
        self.visible_parts: list[str] = []
        self.anchor_parts: list[str] = []
        self.active_attrs: dict[str, str] | None = None
        self.in_title = False
        self.skipped = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self.skipped += 1
        elif not self.skipped and tag == "title":
            self.in_title = True
        elif not self.skipped and tag == "a":
            self.active_attrs = {key: value or "" for key, value in attrs}
            self.anchor_parts.clear()

    def handle_data(self, data):
        if self.skipped:
            return
        self.visible_parts.append(data)
        if self.in_title:
            self.title_parts.append(data)
        if self.active_attrs is not None:
            self.anchor_parts.append(data)

    def handle_endtag(self, tag):
        if tag in _SKIP and self.skipped:
            self.skipped -= 1
        elif not self.skipped and tag == "title":
            self.in_title = False
        elif not self.skipped and tag == "a" and self.active_attrs is not None:
            attrs, self.active_attrs = self.active_attrs, None
            href = attrs.get("href", "")
            if href and not href.lower().startswith(("javascript:", "mailto:", "tel:")):
                absolute = resolve_page_link(self.url, href)
                if absolute:
                    self.anchors.append(Anchor(absolute, _inline_text(self.anchor_parts), attrs))


def parse_page(html: str, base_url: str) -> ParsedPage:
    """广度采集、深度遍历和手动试采统一使用相同的链接解析逻辑。"""
    parser = _PageParser(base_url)
    parser.feed(html)
    parser.close()
    return ParsedPage(_inline_text(parser.title_parts), parser.anchors, _inline_text(parser.visible_parts, " "))


@dataclass(frozen=True)
class Document:
    title: str
    published: str
    body: str
    attachments: list[tuple[str, str]]
    embedded_pdfs: list[tuple[str, str]]


class _BodyParser(HTMLParser):
    """只在站群正文容器内提取文本，保留段落和表格行列。"""

    def __init__(self, body_classes, *, plain_body=False):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.bodies = []
        self.active = None
        self.skipped = 0
        self.inline_scripts = []
        self.body_classes = body_classes
        self.plain_body = plain_body

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        active_root = self.active is None and self.skipped == 0 and (
            tag == "article" or (self.plain_body and tag == "body")
            or bool(self.body_classes.intersection((attrs.get("class") or "").split()
                                                       + [attrs.get("id") or ""]))
        )
        if active_root:
            self.active = []
        if tag in _SKIP:
            self.skipped += 1
        if self.active is not None and not self.skipped and tag in _BLOCK:
            self.active.append("\n")
        if tag not in _VOID:
            self.stack.append((tag, active_root))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                closed = self.stack[index:]
                del self.stack[index:]
                for name, root in reversed(closed):
                    if name in _SKIP:
                        self.skipped -= 1
                    elif self.active is not None and not self.skipped:
                        if name in {"td", "th"}:
                            self.active.append(" | ")
                        elif name in _BLOCK:
                            self.active.append("\n")
                    if root:
                        self.bodies.append("".join(self.active))
                        self.active = None
                return

    def handle_data(self, data):
        if self.active is not None and not self.skipped:
            self.active.append(re.sub(r"\s+", " ", data))
        elif self.active is not None and self.stack and self.stack[-1][0] == "script":
            self.inline_scripts.append(data)


def parse_article(html: str, url: str, *, page=None) -> Document:
    """保留正文区的段落和表格，以及同页登记的附件 URL 参数。"""

    parts = urlsplit(url)
    site = site_name(parts.hostname)
    # 招标网的正式公告详情是只含公告本身的 HTML，正文直接在 body 内，页面没有 title。
    plain_notice = site == "zb" and parts.path.lower() == "/portal/documentview.do"
    classes = BODY_CLASSES.get(site, set())
    if site == "faculty" and not re.fullmatch(r"/[\w-]+/(?:zh_CN|en)/index\.htm", parts.path, re.I):
        # 教师主页的介绍容器只用于个人首页，避免在教师名录和导航页抽取同名版块。
        classes = set()
    parser = _BodyParser(_BODY | classes, plain_body=plain_notice)
    parser.feed(html)
    parser.close()
    if page is None:
        page = parse_page(html, url)
    body = max(parser.bodies, key=len, default="")
    lines = [line.strip(" |\t") for line in body.splitlines()]
    body = "\n".join(line for line in lines if line)
    published = ""
    # 优先从正文前的元数据附近找日期，避免将正文里的考试日期当成发布日期。
    prefix = page.visible_text.partition(body.split("\n", 1)[0])[0] if body else ""
    if not prefix or len(prefix) > 2500:
        prefix = page.visible_text[:1000]
    match = _DATE.search(prefix)
    if match:
        try:
            published = date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass

    attachments = {}
    for anchor in page.anchors:
        target = urlsplit(anchor.href)
        if target.scheme in {"https", "http"} and (
            "downloadattachurl" in target.query.lower() or _ATTACHMENT.search(target.path)
            or _ATTACHMENT.search(anchor.text)
        ):
            clean = target._replace(fragment="").geturl()
            attachments.setdefault(clean, anchor.text or target.path.rsplit("/", 1)[-1])
    title = page.title.split("-华中师范大学", 1)[0].strip()
    if not title and plain_notice and body:
        # 没有单独标题时从原文首个非空段落取标题，并保留完整公告正文。
        title = body.split("\n", 1)[0][:120].strip()
    embeds = {}
    # 登记正文明确展示给读者的内嵌 PDF。普通附件按钮保持独立的访问状态。
    for script in parser.inline_scripts:
        for match in _PDF_VIEWER.finditer(script):
            address = resolve_page_link(url, match[1])
            if not address:
                continue
            target = urlsplit(address)
            if target.scheme == "https" and target.netloc == urlsplit(url).netloc:
                embeds[target._replace(fragment="").geturl()] = "页面内嵌 PDF"
    return Document(title, published, body, [(name, link) for link, name in attachments.items()],
                    [(name, link) for link, name in embeds.items()])


def list_links(html: str, url: str, seed: str) -> tuple[list[str], str | None]:
    """从实际锚点取得同源正文和下一页，并限制在配置的栏目路径内。"""

    page = parse_page(html, url)
    source = urlsplit(seed)
    prefix = source.path.removesuffix(".htm") + "/"
    articles = {}
    next_page = None
    for anchor in page.anchors:
        target = urlsplit(anchor.href)
        if target.scheme != "https" or target.netloc != source.netloc or target.query:
            continue
        normalized_url = target._replace(fragment="").geturl()
        if re.fullmatch(r"/info/\d+/\d+\.htm", target.path):
            articles.setdefault(normalized_url, None)
        if (anchor.text.strip(" \u00a0>›»") in {"下页", "下一页"}
            and target.path.startswith(prefix)
            and re.fullmatch(r"\d+\.htm", target.path[len(prefix):]) and next_page is None):
            next_page = normalized_url
    return list(articles), next_page
