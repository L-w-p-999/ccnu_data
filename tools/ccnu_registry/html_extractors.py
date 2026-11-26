"""面向机构名录和公众号线索的 HTML 结构化解析器。"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .config import WECHAT_PAGE_KEYWORDS
from .models import Anchor, DirectoryEntry, ImageReference, ParsedPage


def normalize_space(value: str) -> str:
    """合并页面排版产生的连续空白，但保留中文标点。"""

    return re.sub(r"\s+", " ", value).strip()


def resolve_page_link(base_url: str, value: str) -> str | None:
    """单个损坏的 href 或 src 不应中断整页解析。"""

    try:
        return urljoin(base_url, value)
    except ValueError:
        return None


class _DirectoryParser(HTMLParser):
    """读取带“◆”标志的机构列表项及其中的全部链接。"""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.entries: list[DirectoryEntry] = []
        self._li_depth = 0
        self._text_parts: list[str] = []
        self._anchors: list[Anchor] = []
        self._active_anchor: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        if tag == "li":
            if self._li_depth == 0:
                self._text_parts = []
                self._anchors = []
            self._li_depth += 1
        elif tag == "a" and self._li_depth > 0:
            self._active_anchor = {
                "href": attributes.get("href", ""),
                "attrs": attributes,
                "text": [],
            }

    def handle_data(self, data: str) -> None:
        if self._li_depth > 0:
            self._text_parts.append(data)
            if self._active_anchor is not None:
                self._active_anchor["text"].append(data)  # type: ignore[index]

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._active_anchor is not None:
            href = str(self._active_anchor["href"])
            text = normalize_space("".join(self._active_anchor["text"]))  # type: ignore[arg-type]
            absolute = resolve_page_link(self.base_url, href) if href else None
            if absolute:
                self._anchors.append(
                    Anchor(
                        href=absolute,
                        text=text,
                        attributes=dict(self._active_anchor["attrs"]),  # type: ignore[arg-type]
                    )
                )
            self._active_anchor = None
        elif tag == "li" and self._li_depth > 0:
            self._li_depth -= 1
            if self._li_depth == 0:
                raw_text = normalize_space("".join(self._text_parts))
                if "◆" in raw_text and self._anchors:
                    name = normalize_space(raw_text.replace("◆", "", 1))
                    # 多个相邻链接之间的换行会被压成空格；中文顿号、逗号等已经
                    # 承担分隔作用，保留额外空格反而会污染机构正式名称。
                    name = re.sub(r"([、，；：])\s+", r"\1", name)
                    self.entries.append(DirectoryEntry(name=name, anchors=list(self._anchors)))


class _PageParser(HTMLParser):
    """提取普通官网中的链接、图片属性和可见文本。"""

    _IGNORED_TAGS = {"script", "style", "noscript", "svg"}

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.anchors: list[Anchor] = []
        self.images: list[ImageReference] = []
        self.visible_parts: list[str] = []
        self.title_parts: list[str] = []
        self._active_anchor: dict[str, object] | None = None
        self._ignored_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        if tag in self._IGNORED_TAGS:
            self._ignored_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "a" and self._ignored_depth == 0:
            self._active_anchor = {
                "href": attributes.get("href", ""),
                "attrs": attributes,
                "text": [],
            }
        elif tag == "img" and self._ignored_depth == 0:
            src = attributes.get("src", "") or attributes.get("data-src", "")
            absolute = resolve_page_link(self.base_url, src) if src else None
            if absolute:
                self.images.append(
                    ImageReference(
                        src=absolute,
                        alt=attributes.get("alt", ""),
                        title=attributes.get("title", ""),
                        css_class=attributes.get("class", ""),
                        element_id=attributes.get("id", ""),
                    )
                )

    def handle_data(self, data: str) -> None:
        if self._ignored_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        self.visible_parts.append(data)
        if self._active_anchor is not None:
            self._active_anchor["text"].append(data)  # type: ignore[index]

    def handle_endtag(self, tag: str) -> None:
        if tag in self._IGNORED_TAGS and self._ignored_depth > 0:
            self._ignored_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._active_anchor is not None:
            href = str(self._active_anchor["href"])
            if href and not href.lower().startswith(("javascript:", "mailto:", "tel:")):
                absolute = resolve_page_link(self.base_url, href)
                if absolute:
                    self.anchors.append(
                        Anchor(
                            href=absolute,
                            text=normalize_space("".join(self._active_anchor["text"])),  # type: ignore[arg-type]
                            attributes=dict(self._active_anchor["attrs"]),  # type: ignore[arg-type]
                        )
                    )
            self._active_anchor = None


def parse_directory(html: str, base_url: str) -> list[DirectoryEntry]:
    """解析一个学校机构名录页面。"""

    parser = _DirectoryParser(base_url)
    parser.feed(html)
    parser.close()
    return parser.entries


def parse_page(html: str, base_url: str) -> ParsedPage:
    """解析官网页面，供后续线索发现复用。"""

    parser = _PageParser(base_url)
    parser.feed(html)
    parser.close()
    return ParsedPage(
        title=normalize_space("".join(parser.title_parts)),
        anchors=parser.anchors,
        images=parser.images,
        visible_text=normalize_space(" ".join(parser.visible_parts)),
    )


def find_relevant_internal_pages(page: ParsedPage, page_url: str, limit: int = 2) -> list[str]:
    """寻找少量可能展示公众号信息的同站页面。"""

    host = urlsplit(page_url).hostname
    selected: list[str] = []
    for anchor in page.anchors:
        candidate_host = urlsplit(anchor.href).hostname
        searchable = f"{anchor.text} {anchor.href}".lower()
        if candidate_host != host or not any(word.lower() in searchable for word in WECHAT_PAGE_KEYWORDS):
            continue
        if anchor.href not in selected and anchor.href != page_url:
            selected.append(anchor.href)
        if len(selected) >= limit:
            break
    return selected


def find_wechat_candidates(page: ParsedPage, source_url: str) -> list[dict[str, str]]:
    """从页面中提取公众号文章、二维码和文字线索。

    这些结果只是候选项。尤其是公众号文章链接可能指向转载内容，必须取得账号
    名称和认证主体后才能升级为正式账号。
    """

    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def append(candidate_type: str, value: str, context: str) -> None:
        key = (candidate_type, value)
        if value and key not in seen:
            seen.add(key)
            candidates.append(
                {
                    "candidate_type": candidate_type,
                    "candidate_value": value,
                    "context": normalize_space(context)[:500],
                    "source_url": source_url,
                }
            )

    for anchor in page.anchors:
        host = (urlsplit(anchor.href).hostname or "").lower()
        attributes = " ".join(anchor.attributes.values())
        context = f"{anchor.text} {attributes}"
        lowered_context = context.lower()
        if host == "mp.weixin.qq.com":
            append("公众号文章链接", anchor.href, context)
        elif any(marker in lowered_context for marker in ("分享到微信", "bds_weixin", "share-weixin", "wechat-share")):
            # 社交分享按钮只能证明页面允许分享，不能证明网站拥有对应公众号。
            continue
        elif any(keyword in context for keyword in ("微信公众号", "微信公众", "官方微信")):
            append("公众号相关链接", anchor.href, context)

    # “WechatIMG...”常常只是从微信客户端上传的普通新闻图片，短字符串“gzh”
    # 也会误中 hangzhou、zhengzhi 等文件名。这里只保留明确表示二维码或公众号
    # 的文件名模式；中文 alt/title 仍可作为独立强信号。
    image_pattern = re.compile(
        r"(?:qrcode|qr[-_]?code|gongzhonghao|erweima|"
        r"weixin[0-9_-]*\.(?:png|jpe?g|gif)(?:\?|$)|"
        r"gzh[0-9_-]*\.(?:png|jpe?g|gif)(?:\?|$))",
        re.I,
    )
    for image in page.images:
        context = " ".join(
            (image.alt, image.title, image.css_class, image.element_id, image.src)
        )
        has_chinese_signal = any(
            keyword in context for keyword in ("微信公众号", "官方微信", "微信二维码", "关注微信")
        )
        is_weibo_only = "微博二维码" in context and "微信" not in context.replace("微博二维码", "")
        if not is_weibo_only and (image_pattern.search(context) or has_chinese_signal):
            append("公众号二维码候选", image.src, context)

    text_pattern = re.compile(
        r"(?:微信公众号|官方微信|微信公众平台)\s*[：:]\s*([^，。；;：:\s]{2,40})"
    )
    for match in text_pattern.finditer(page.visible_text):
        value = match.group(1)
        if value.lower().startswith(
            ("上一篇", "下一篇", "copyright", "版权所有", "http", "www")
        ):
            continue
        append("公众号文字线索", value, match.group(0))

    return candidates

